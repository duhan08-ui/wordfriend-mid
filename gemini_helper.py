"""제미나이로 단어 뜻·이모지 채우기 (관리 웹 전용).

- 키는 Streamlit Secrets 의 GEMINI_API_KEY (없으면 이 기능은 꺼짐)
- 모델은 키로 쓸 수 있는 목록에서 자동으로 고른다 (flash 계열 우선, 이름이 바뀌어도 동작하게)
- 채운 값은 형식 검사를 통과한 것만 쓴다: 뜻은 쉼표 없이 짧게, 이모지는 그림 글자 하나
"""
import json
import re
import unicodedata

import time

import requests

API = "https://generativelanguage.googleapis.com/v1beta"
TIMEOUT = 60
BATCH = 40  # 한 번에 물어보는 단어 수


class GeminiError(RuntimeError):
    """화면에 보여도 되는 오류 (주소·키를 담지 않는다)"""


def _headers(key):
    # 키는 주소(?key=)가 아니라 머리글로 보낸다 → 오류 문구에 키가 찍히지 않게
    return {"x-goog-api-key": key}


def _models(key):
    try:
        r = requests.get(f"{API}/models", params={"pageSize": 200}, headers=_headers(key), timeout=TIMEOUT)
    except requests.RequestException as e:
        raise GeminiError(f"제미나이에 연결하지 못했어요 ({type(e).__name__})") from None
    if r.status_code >= 400:
        raise GeminiError(f"모델 목록을 못 받았어요 (HTTP {r.status_code}) — 키를 확인해 주세요")
    return r


def ranked_models(key: str):
    """generateContent 를 지원하는 모델을 좋은 순서로: flash(빠르고 싼 것) → pro, 같은 종류면 버전이 높은 것부터."""
    r = _models(key)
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

    return sorted(set(names), key=score, reverse=True)


def pick_model(key: str) -> str:
    return ranked_models(key)[0]


def _generate(key, models, prompt, temperature):
    """모델을 차례로 써 보며 응답 글을 받는다. 바쁨(429·5xx)이면 잠깐 쉬고 다시, 그래도 안 되면 다음 모델.
    반환: (글, 실제로 쓴 모델)"""
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": temperature},
    }
    last = "알 수 없는 오류"
    for model in models[:3]:
        for wait in (0, 3, 8):
            if wait:
                time.sleep(wait)
            try:
                r = requests.post(f"{API}/models/{model}:generateContent", headers=_headers(key),
                                  json=body, timeout=TIMEOUT)
            except requests.RequestException as e:
                last = f"{model}: 연결 실패 ({type(e).__name__})"
                continue
            if r.status_code == 200:
                try:
                    return r.json()["candidates"][0]["content"]["parts"][0]["text"], model
                except Exception:
                    last = f"{model}: 응답 형식이 달라요"
                    break
            last = f"{model}: HTTP {r.status_code}"
            if r.status_code in (429, 500, 502, 503, 504):
                continue        # 바쁨 → 잠깐 뒤 다시
            break               # 그 밖의 오류 → 다음 모델
    raise GeminiError(f"제미나이가 지금 답하지 않아요 ({last}). 잠시 뒤 다시 해 주세요")


def _parse_array(text):
    try:
        arr = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", text, re.S)
        arr = json.loads(m.group(0)) if m else []
    return arr if isinstance(arr, list) else []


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
    models = ranked_models(key)
    if model in models:
        models.remove(model)
        models.insert(0, model)   # 지난번에 잘 된 모델부터
    out = {}
    for i in range(0, len(words), BATCH):
        chunk = words[i:i + BATCH]
        text, model = _generate(key, models, _prompt(chunk, level), 0.2)
        arr = _parse_array(text)
        asked = {w.lower() for w in chunk}
        for item in arr:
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
        "3. 사실만: 어원(접두사·뿌리)은 실제로 맞을 때만 쓰고, 지어낸 어원·억지 말장난·발음 끼워 맞추기 금지.\n"
        "   상표·연예인·게임·작품 이름 금지. 무섭거나 아이에게 맞지 않는 내용 금지. 맞춤법을 지킬 것.\n"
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
    models = ranked_models(key)
    if model in models:
        models.remove(model)
        models.insert(0, model)
    out = {}
    failed = None
    for i in range(0, len(pairs), BATCH):
        chunk = pairs[i:i + BATCH]
        try:
            text, model = _generate(key, models, _tip_prompt(chunk, level), 0.4)
        except GeminiError as e:
            failed = e          # 이 묶음만 건너뛰고, 만든 것까지는 돌려준다 (다음에 단추를 누르면 나머지만)
            continue
        arr = _parse_array(text)
        asked = {en.lower() for en, _ in chunk}
        for item in arr:
            if not isinstance(item, dict):
                continue
            en = str(item.get("en", "")).strip().lower()
            tip = _clean_tip(str(item.get("tip", "")))
            if en in asked and tip:
                out[en] = tip
    if failed and not out:
        raise failed
    return out, model
