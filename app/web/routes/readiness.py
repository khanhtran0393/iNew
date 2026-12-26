from fastapi import APIRouter, Depends, Query
from app.models import User
from app.web.auth import get_current_user
from app.services.readiness import build_readiness

router = APIRouter(tags=['readiness'])

@router.get('/api/system/readiness')
def readiness(operation: str = Query('video', pattern='^(video|voice|one_click|scenes|script)$'),
              user: User = Depends(get_current_user)):
    return build_readiness(operation)
