import os
import uuid
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from backend.app.core.config import settings
from backend.app.core.database import get_db
from backend.app.core.upload_security import (
    ALLOWED_RECEIPT_EXTENSIONS,
    resolve_safe_storage_path,
    validate_file_magic_bytes,
)
from backend.app.models.models import Expense, TripMember, User
from backend.app.api.v1.deps import get_current_user

router = APIRouter(prefix="/receipts", tags=["Receipts"])

MEDIA_TYPE_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}

@router.post("/upload/{expense_id}")
async def upload_receipt(
    expense_id: str,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    expense = db.query(Expense).filter(Expense.id == expense_id).first()
    if not expense:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Expense not found.")
        
    member = db.query(TripMember).filter(
        TripMember.trip_id == expense.trip_id,
        TripMember.user_id == current_user.id
    ).first()
    if not member:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden.")

    if not file.filename:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No file selected.")
        
    _, ext = os.path.splitext(file.filename.lower())
    if ext not in ALLOWED_RECEIPT_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file format. Allowed: {', '.join(sorted(ALLOWED_RECEIPT_EXTENSIONS))}"
        )
        
    # Read and check size
    content = await file.read()
    if not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty.")
    if len(content) > settings.MAX_UPLOAD_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File exceeds maximum allowed size of {settings.MAX_UPLOAD_SIZE_BYTES // (1024*1024)}MB."
        )

    if not validate_file_magic_bytes(content, ext):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File content does not match a valid image or PDF format."
        )
        
    unique_filename = f"receipt_{uuid.uuid4().hex}{ext}"
    try:
        target_path = resolve_safe_storage_path(settings.STORAGE_DIR, unique_filename)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid upload filename.")

    with open(target_path, "wb") as f:
        f.write(content)
        
    expense.receipt_filename = unique_filename
    db.commit()
    return {"message": "Receipt uploaded successfully.", "filename": unique_filename}

@router.get("/view/{expense_id}")
def view_receipt(
    expense_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    expense = db.query(Expense).filter(Expense.id == expense_id).first()
    if not expense or not expense.receipt_filename:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Receipt not found.")
        
    member = db.query(TripMember).filter(
        TripMember.trip_id == expense.trip_id,
        TripMember.user_id == current_user.id
    ).first()
    if not member:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden.")
        
    try:
        file_path = resolve_safe_storage_path(settings.STORAGE_DIR, expense.receipt_filename)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Receipt not found.")

    if not os.path.isfile(file_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Receipt file missing from storage.")

    clean_name = os.path.basename(file_path)
    _, ext = os.path.splitext(clean_name.lower())
    media_type = MEDIA_TYPE_MAP.get(ext, "application/octet-stream")
        
    return FileResponse(
        file_path,
        media_type=media_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'inline; filename="{clean_name}"',
        },
    )
