from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import AsyncIterator, List
from datetime import datetime

from omicsflow.config import get_settings
from omicsflow.services.database import get_db
from omicsflow.services.storage import get_storage_service
from omicsflow.models.database import Dataset, User
from omicsflow.models.schemas import DatasetCreate, DatasetResponse
from omicsflow.api.deps import get_current_active_user

router = APIRouter(prefix="/datasets", tags=["Datasets"])

_READ_CHUNK = 1024 * 1024


async def file_chunks(upload: UploadFile, chunk_size: int = _READ_CHUNK) -> AsyncIterator[bytes]:
    """Yield an UploadFile in bounded chunks.

    Starlette spools large uploads to a temp file, so reading a slice at a time
    keeps peak memory at one chunk regardless of the declared ceiling.
    """
    while True:
        chunk = await upload.read(chunk_size)
        if not chunk:
            return
        yield chunk


@router.post("/", response_model=DatasetResponse, status_code=status.HTTP_201_CREATED)
async def upload_dataset(
    file: UploadFile = File(...),
    name: str = "",
    description: str = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    from omicsflow.services.storage import UploadTooLarge, get_storage_service

    storage = get_storage_service()
    settings = get_settings()

    # Stream straight to disk. `await file.read()` used to pull the whole body
    # into RAM before writing it — with a 10 GB ceiling that is an OOM, not an
    # upload. save_stream enforces the ceiling as it goes and cleans up.
    try:
        result = await storage.save_stream(
            file_chunks(file),
            filename=name or file.filename,
            user_id=current_user.id,
            max_bytes=settings.max_upload_size,
        )
    except UploadTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(
                f"upload exceeds the {exc.limit} byte limit "
                f"(got at least {exc.seen} bytes)"
            ),
        )
    
    dataset = Dataset(
        name=name or file.filename,
        description=description,
        file_path=result["path"],
        file_size=result["size"],
        file_type=file.content_type,
        checksum=result["checksum"],
        owner_id=current_user.id,
    )
    
    db.add(dataset)
    await db.commit()
    await db.refresh(dataset)
    
    return dataset


@router.get("/", response_model=List[DatasetResponse])
async def list_datasets(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Dataset).where(Dataset.owner_id == current_user.id)
    )
    datasets = result.scalars().all()
    return datasets


@router.get("/{dataset_id}", response_model=DatasetResponse)
async def get_dataset(
    dataset_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    )
    dataset = result.scalar_one_or_none()
    
    if not dataset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found")
    
    return dataset


@router.delete("/{dataset_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_dataset(
    dataset_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    )
    dataset = result.scalar_one_or_none()
    
    if not dataset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found")
    
    if dataset.file_path:
        await get_storage_service().delete_file(dataset.file_path)
    
    await db.delete(dataset)
    await db.commit()
