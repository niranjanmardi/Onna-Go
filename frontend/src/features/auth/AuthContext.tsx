import React, { createContext, useContext, useState, useEffect } from 'react';
import { api, ApiError } from '@/lib/api-client';
import { User } from '@/types';
import { clearAllOfflineData } from '@/lib/offline-db';
import { resetSyncState, resumeSyncQueue } from '@/lib/sync-manager';

interface AuthContextType {
  user: User | null;
  isLoading: boolean;
  login: (identifier: string, password: string) => Promise<void>;
  register: (
    username: string,
    fullName: string,
    email: string,
    password: string,
    defaultCurrency?: string
  ) => Promise<void>;
  logout: () => Promise<void>;
  updateProfile: (data: Partial<User>) => Promise<void>;
  changePassword: (currentPassword: string, newPassword: string) => Promise<void>;
  uploadAvatar: (file: File) => Promise<string>;
  deleteAccount: (confirmation: string) => Promise<void>;
  refreshUser: () => Promise<void>;
}

const AuthContext = createContext<AuthContextType | undefined>(undefined);

export const AuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [user, setUser] = useState<User | null>(() => {
    try {
      const cached = localStorage.getItem('onnago_user') || localStorage.getItem('rupaii_user');
      if (!cached || cached === 'undefined' || cached === 'null') return null;
      return JSON.parse(cached);
    } catch {
      localStorage.removeItem('onnago_user');
      localStorage.removeItem('rupaii_user');
      return null;
    }
  });
  const [isLoading, setIsLoading] = useState<boolean>(() => {
    try {
      const token = localStorage.getItem('onnago_token') || localStorage.getItem('rupaii_token');
      return Boolean(token);
    } catch {
      return false;
    }
  });

  const refreshUser = async () => {
    const token = localStorage.getItem('onnago_token') || localStorage.getItem('rupaii_token');
    if (!token) {
      setUser(null);
      setIsLoading(false);
      return;
    }

    try {
      // Abort controller with 8s timeout to avoid app getting stuck on splash if network hangs
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 8000);
      try {
        const me = await api.get<User>('/auth/me', { signal: controller.signal });
        setUser(me);
        localStorage.setItem('onnago_user', JSON.stringify(me));
      } finally {
        clearTimeout(timeoutId);
      }
    } catch (err: any) {
      // ONLY log out if the server explicitly returned 401 Unauthorized
      if (err instanceof ApiError && err.status === 401) {
        setUser(null);
        localStorage.removeItem('onnago_token');
        localStorage.removeItem('onnago_user');
        localStorage.removeItem('rupaii_token');
        localStorage.removeItem('rupaii_user');
        await clearAllOfflineData();
        resetSyncState();
        if (typeof window !== 'undefined' && !window.location.pathname.includes('/login')) {
          window.location.href = '/login?expired=true';
        }
      } else {
        // Network error, offline, timeout, or transient server issue:
        // Do NOT log out. Preserve stored token and restore cached user data.
        try {
          const cached = localStorage.getItem('onnago_user') || localStorage.getItem('rupaii_user');
          if (cached && cached !== 'undefined' && cached !== 'null') {
            setUser(JSON.parse(cached));
          }
        } catch {
          // Keep current user state
        }
      }
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    refreshUser();

    const handleOnline = () => {
      const token = localStorage.getItem('onnago_token') || localStorage.getItem('rupaii_token');
      if (token) {
        api.get<User>('/auth/me')
          .then((me) => {
            setUser(me);
            localStorage.setItem('onnago_user', JSON.stringify(me));
          })
          .catch(async (err) => {
            if (err instanceof ApiError && err.status === 401) {
              await clearAllOfflineData();
              resetSyncState();
              setUser(null);
              localStorage.removeItem('onnago_token');
              localStorage.removeItem('onnago_user');
              localStorage.removeItem('rupaii_token');
              localStorage.removeItem('rupaii_user');
            }
          });
      }
    };

    const handleAuthRequired = async () => {
      setUser(null);
      localStorage.removeItem('onnago_token');
      localStorage.removeItem('onnago_user');
      localStorage.removeItem('rupaii_token');
      localStorage.removeItem('rupaii_user');
    };

    window.addEventListener('online', handleOnline);
    window.addEventListener('onnago:auth-required', handleAuthRequired);
    return () => {
      window.removeEventListener('online', handleOnline);
      window.removeEventListener('onnago:auth-required', handleAuthRequired);
    };
  }, []);

  const login = async (identifier: string, password: string) => {
    setIsLoading(true);
    try {
      const data = await api.post<{ access_token: string; user: User }>('/auth/login', {
        email: identifier.trim(),
        password,
      });

      // Account switch detection: If a different user was previously logged in, clear all offline stores
      const prevUserStr = localStorage.getItem('onnago_user') || localStorage.getItem('rupaii_user');
      if (prevUserStr) {
        try {
          const prevUser = JSON.parse(prevUserStr);
          if (prevUser && prevUser.id && prevUser.id !== data.user.id) {
            await clearAllOfflineData();
            resetSyncState();
          }
        } catch {
          await clearAllOfflineData();
          resetSyncState();
        }
      }

      localStorage.setItem('onnago_token', data.access_token);
      localStorage.setItem('onnago_user', JSON.stringify(data.user));
      setUser(data.user);
      resumeSyncQueue();
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('onnago:auth-changed'));
      }
    } finally {
      setIsLoading(false);
    }
  };

  const register = async (
    username: string,
    fullName: string,
    email: string,
    password: string,
    defaultCurrency = 'INR'
  ) => {
    setIsLoading(true);
    try {
      const data = await api.post<{ access_token: string; user: User }>('/auth/register', {
        username: username.trim().toLowerCase(),
        full_name: fullName.trim(),
        email: email.trim().toLowerCase(),
        password,
        default_currency: defaultCurrency,
      });

      // Clear previous user's offline data on registering a new account
      await clearAllOfflineData();
      resetSyncState();

      localStorage.setItem('onnago_token', data.access_token);
      localStorage.setItem('onnago_user', JSON.stringify(data.user));
      setUser(data.user);
      resumeSyncQueue();
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('onnago:auth-changed'));
      }
    } finally {
      setIsLoading(false);
    }
  };

  const logout = async () => {
    try {
      await api.post('/auth/logout');
    } catch {
      // Ignore network errors on logout
    } finally {
      // Clear ALL IndexedDB stores (outbox, cached trips, cached details) and runtime caches
      await clearAllOfflineData();
      resetSyncState();
      localStorage.removeItem('onnago_token');
      localStorage.removeItem('onnago_user');
      localStorage.removeItem('rupaii_token');
      localStorage.removeItem('rupaii_user');
      setUser(null);
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('onnago:auth-changed'));
      }
    }
  };

  const updateProfile = async (data: Partial<User>) => {
    const updated = await api.put<User>('/auth/me', data);
    setUser(updated);
    localStorage.setItem('onnago_user', JSON.stringify(updated));
  };

  const changePassword = async (currentPassword: string, newPassword: string) => {
    const res = await api.post<{ message: string; access_token?: string }>('/auth/change-password', {
      current_password: currentPassword,
      new_password: newPassword,
    });
    if (res?.access_token) {
      localStorage.setItem('onnago_token', res.access_token);
    }
  };

  const uploadAvatar = async (file: File): Promise<string> => {
    const res = await api.uploadFile('/auth/avatar', file);
    if (res && res.avatar_url) {
      const updatedUser = { ...user!, avatar_url: res.avatar_url };
      setUser(updatedUser);
      localStorage.setItem('onnago_user', JSON.stringify(updatedUser));
      return res.avatar_url;
    }
    return '';
  };

  const deleteAccount = async (confirmation: string) => {
    await api.delete('/auth/me', { confirmation });
    localStorage.removeItem('onnago_token');
    localStorage.removeItem('onnago_user');
    localStorage.removeItem('rupaii_token');
    localStorage.removeItem('rupaii_user');
    setUser(null);
  };

  return (
    <AuthContext.Provider
      value={{
        user,
        isLoading,
        login,
        register,
        logout,
        updateProfile,
        changePassword,
        uploadAvatar,
        deleteAccount,
        refreshUser,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
};

export const useAuth = () => {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
};
