"""Core가 발급한 사용자별 업로드 키 중 문서 분석이 가능한 파일만 선택한다."""

import re

_UPLOAD = re.compile(
    r"uploads/([1-9][0-9]{0,18})/"
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}/"
    r"([A-Za-z0-9가-힣ㄱ-ㅎㅏ-ㅣ _().-]{1,150})"
)


def is_reader_document(key: object, owner: object) -> bool:
    if type(owner) is not int or not isinstance(key, str) or len(key) > 215:
        return False
    match = _UPLOAD.fullmatch(key)
    if not match or match[1] != str(owner):
        return False
    name = match[2]
    stem, _, ext = name.rpartition(".")
    return (name == name.strip() and ".." not in name and bool(stem.strip())
            and ext.lower() in {"pdf", "png", "jpg", "jpeg"})
