"""Administrator control for the Xingchi gateway privacy setting."""
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, VERSION
from sqlalchemy.exc import SQLAlchemyError

from admin.platform.xingchi import privacy_settings
from admin.platform.xingchi.privacy_settings import PrivacyMode
from admin.security import require_admin


router = APIRouter(dependencies=[Depends(require_admin)])


class PrivacySetting(BaseModel):
    mode: PrivacyMode

    if VERSION.startswith("2."):
        model_config = {"extra": "forbid"}
    else:
        class Config:
            extra = "forbid"


@router.get("/privacy", response_model=PrivacySetting)
def get_privacy(response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"mode": privacy_settings.get_mode()}
    except SQLAlchemyError:
        raise HTTPException(503, "暂时无法读取星驰隐私保护设置。") from None


@router.put("/privacy", response_model=PrivacySetting)
def set_privacy(body: PrivacySetting, response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"mode": privacy_settings.set_mode(body.mode)}
    except SQLAlchemyError:
        raise HTTPException(503, "暂时无法保存星驰隐私保护设置。") from None
