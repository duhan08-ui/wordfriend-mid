"""제미나이로 단어 뜻·이모지 채우기 (관리 웹 전용).

- 키는 Streamlit Secrets 의 GEMINI_API_KEY (없으면 이 기능은 꺼짐)
- 모델은 키로 쓸 수 있는 목록에서 자동으로 고른다 (flash 계열 우선, 이름이 바뀌어도 동작하게)
- 채운 값은 형식 검사를 통과한 것만 쓴다: 뜻은 쉼표 없이 짧게, 이모지는 그림 글자 하나
"""
import json
import re
import unicodedata

import requests

API = "https://generativelanguage.googleapis.com/v1beta"
TIMEOUT = 60
BATCH = 40  # 한 번에 물어보는 단어 수


def pick_model(key: str) -> str:
    """generateContent 를 지원하는 모델 중 flash(빠르고 싼 것) → pro 순으로, 버전이 높은 것을 고른다."""
    r = requests.get(f"{API}/models", params={"key": key, "pageSize": 200}, timeout=TIMEOUT)
    r.raise_for_status()
    names = []
    for m in r.json().get("models", []):
        if "generateContent" not in (m.get("supportedGenerationMethods") or []):
            continue
        n = m.get("name", "").split("/")[-1]
        if not n.startswith("gemini-"):
            continue
        if any(bad in n for bad in ("lite", "image", "tts", "audio", "live", "embedding", "thinking", "exp", "preview")):
            continue
        names.append(n)
    if not names:
        raise RuntimeError("이 키로 쓸 수 있는 제미나이 모델이 없어요")

    def score(n):
        ver = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        v = float(ver.group(1)) if ver else 0.0
        kind = 2 if "flash" in n else (1 if "pro" in n else 0)
        return (kind, v, -len(n))

    return max(names, key=score)


def _prompt(words, level):
    who = ("초등학생(초3)이 영어 단어를 처음 배우는 앱" if level == "elem"
           else "중학생 수준부터 영어를 다시 공부하는 사람용 앱")
    lines = "\n".join(f"- {w}" for w in words)
    return (
        f"{who}에 넣을 영어 단어의 우리말 뜻과 이모지를 정해 줘.\n"
        "규칙:\n"
        "1. ko: 가장 흔한 뜻 1~2개, 짧게. 뜻이 둘이면 가운뎃점(·)으로 잇기. 쉼표 금지. 15자 이내.\n"
        "2. emoji: 단어를 떠올리게 하는 그림 글자(이모지) 딱 1개. 마땅한 것이 없으면 빈 문자열.\n"
        "3. 단어 철자는 받은 그대로 en 에 넣기.\n"
        "출력: JSON 배열만. 예: [{\"en\":\"apple\",\"ko\":\"사과\",\"emoji\":\"🍎\"}]\n"
        f"단어:\n{lines}"
    )


def _clean_ko(s: str) -> str:
    s = (s or "").strip().replace(",", "·").replace("，", "·")
    s = re.sub(r"\s*·\s*", "·", s)
    s = re.sub(r"\s+", " ", s)
    return s[:20]


def _is_emoji_char(ch: str) -> bool:
    cp = ord(ch)
    return (0x1F000 <= cp <= 0x1FAFF) or (0x2600 <= cp <= 0x27BF) or (0x2B00 <= cp <= 0x2BFF) or cp in (0x200D, 0xFE0F) \
        or (0x1F1E6 <= cp <= 0x1F1FF) or unicodedata.category(ch) == "So"


def _clean_emoji(s: str) -> str:
    s = (s or "").strip()
    if not s or len(s) > 8 or not all(_is_emoji_char(c) or c in "⃣" for c in s):
        return ""
    return s


def fill(words, level, key, model=None):
    """words: 영어 단어 목록 → {영어(소문자): {"ko":..., "emoji":...}}. 형식이 틀린 답은 빠진다."""
    words = [w for w in dict.fromkeys(w.strip() for w in words) if w]
    if not words:
        return {}, model
    model = model or pick_model(key)
    out = {}
    for i in range(0, len(words), BATCH):
        chunk = words[i:i + BATCH]
        body = {
            "contents": [{"parts": [{"text": _prompt(chunk, level)}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
        r = requests.post(f"{API}/models/{model}:generateContent", params={"key": key},
                          json=body, timeout=TIMEOUT)
        r.raise_for_status()
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        try:
            arr = json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\[.*\]", text, re.S)
            arr = json.loads(m.group(0)) if m else []
        asked = {w.lower() for w in chunk}
        for item in arr if isinstance(arr, list) else []:
            if not isinstance(item, dict):
                continue
            en = str(item.get("en", "")).strip().lower()
            if en not in asked:
                continue
            ko = _clean_ko(str(item.get("ko", "")))
            if not ko:
                continue
            out[en] = {"ko": ko, "emoji": _clean_emoji(str(item.get("emoji", "")))}
    return out, model


# ---------------- 기억 요령 (틀린 단어 아래에 보여 줄 한 줄) ----------------

def _tip_prompt(pairs, level):
    if level == "elem":
        who = ("초등학교 3학년 아이가 영어 단어를 틀렸을 때 보여 줄 '기억 요령'이야. "
               "아이가 바로 알아듣는 쉬운 말, 반말 말투(~해, ~야)로.")
    else:
        who = ("중학생 수준 영어를 공부하는 사람이 단어를 틀렸을 때 보여 줄 '기억 요령'이야. "
               "존댓말 없이 간결한 설명체(~이다, ~로 기억)로.")
    lines = "\n".join(f"- {en} = {ko}" for en, ko in pairs)
    return (
        f"{who}\n"
        "규칙:\n"
        "1. 단어마다 한 줄, 40자 이내 우리말.\n"
        "2. 소리·모양 연상, 쉬운 예문 조각, 비슷한 단어와 구별 중 가장 기억에 남는 것 하나.\n"
        "3. 틀린 정보나 억지 발음 연상 금지. 무섭거나 아이에게 부적절한 내용 금지.\n"
        "4. 영어 단어를 다시 쓸 때는 철자 그대로.\n"
        "출력: JSON 배열만. 예: [{\"en\":\"giraffe\",\"tip\":\"목이 길~어서 높은 잎을 먹는 기린\"}]\n"
        f"단어:\n{lines}"
    )


def _clean_tip(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())
    if not s or len(s) > 60:
        return ""
    return s


def tips(pairs, level, key, model=None):
    """pairs: [(영어, 뜻)] → {영어(소문자): 기억 요령}. 형식이 틀린 답은 빠진다."""
    seen = set()
    pairs = [(en.strip(), ko.strip()) for en, ko in pairs
             if en.strip() and en.strip().lower() not in seen and not seen.add(en.strip().lower())]
    if not pairs:
        return {}, model
    model = model or pick_model(key)
    out = {}
    for i in range(0, len(pairs), BATCH):
        chunk = pairs[i:i + BATCH]
        body = {
            "contents": [{"parts": [{"text": _tip_prompt(chunk, level)}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4},
        }
        r = requests.post(f"{API}/models/{model}:generateContent", params={"key": key},
                          json=body, timeout=TIMEOUT)
        r.raise_for_status()
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        try:
            arr = json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\[.*\]", text, re.S)
            arr = json.loads(m.group(0)) if m else []
        asked = {en.lower() for en, _ in chunk}
        for item in arr if isinstance(arr, list) else []:
            if not isinstance(item, dict):
                continue
            en = str(item.get("en", "")).strip().lower()
            tip = _clean_tip(str(item.get("tip", "")))
            if en in asked and tip:
                out[en] = tip
    return out, model
