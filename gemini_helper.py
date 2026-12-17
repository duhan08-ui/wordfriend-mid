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


class GeminiQuota(GeminiError):
    """오늘 쓸 수 있는 양(하루 한도)을 다 썼다 — 다시 눌러도 오늘은 안 됨"""


def _quota_info(r):
    """429 응답에서 (하루 한도인지, 기다리라는 초) 를 읽는다. 못 읽으면 (False, None)"""
    daily, wait = False, None
    try:
        err = r.json().get("error", {})
        if re.search(r"per ?day|PerDay|daily", str(err.get("message", "")), re.I):
            daily = True
        for d in err.get("details") or []:
            t = d.get("@type", "")
            if t.endswith("QuotaFailure"):
                for v in d.get("violations") or []:
                    if "PerDay" in (v.get("quotaId", "") + v.get("quotaMetric", "")):
                        daily = True
            elif t.endswith("RetryInfo"):
                m = re.match(r"([0-9.]+)s", str(d.get("retryDelay", "")))
                if m:
                    wait = float(m.group(1))
    except Exception:
        pass
    return daily, wait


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
        if any(bad in n for bad in ("image", "tts", "audio", "live", "embedding", "thinking", "exp", "preview")):
            continue
        names.append(n)
    if not names:
        raise RuntimeError("이 키로 쓸 수 있는 제미나이 모델이 없어요")

    def score(n):
        ver = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        v = float(ver.group(1)) if ver else 0.0
        kind = 2 if "flash" in n else (1 if "pro" in n else 0)
        return (kind, v, -len(n))

    ranked = sorted(set(names), key=score, reverse=True)
    # 무료 등급은 flash 가 하루 20번뿐이라, 셋째 자리에 하루 한도가 훨씬 큰 flash-lite 를 둔다
    # (flash 가 되면 flash 를 쓰고, 오늘 한도가 끝났을 때만 lite 로 넘어감)
    full = [n for n in ranked if "flash" in n and "lite" not in n]
    lite = [n for n in ranked if "flash-lite" in n]
    rest = [n for n in ranked if n not in full and n not in lite and "lite" not in n]
    return full[:2] + lite[:1] + full[2:] + rest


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
    daily_models = 0
    tried = models[:3]
    for model in tried:
        extra = 0
        for wait in (0, 3, 8, -1):
            if wait == -1:          # 분당 한도: 제미나이가 알려 준 만큼(최대 60초) 한 번 더 기다려 본다
                if not extra:
                    break
                wait = extra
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
            if r.status_code == 429:
                daily, hint = _quota_info(r)
                if daily:           # 이 모델은 오늘 한도 끝 → 바로 다음 모델
                    daily_models += 1
                    break
                if hint:
                    extra = min(60.0, hint + 1)
                continue
            if r.status_code in (500, 502, 503, 504):
                continue        # 바쁨 → 잠깐 뒤 다시
            break               # 그 밖의 오류 → 다음 모델
    if daily_models and daily_models == len(tried):
        raise GeminiQuota("오늘 제미나이 무료 사용량을 다 썼어요. 한도는 매일 오후 5시(한국 시간)쯤 다시 채워져요. "
                          "그 뒤에 다시 눌러 주세요 (만든 것까지는 저장돼요)")
    raise GeminiError(f"제미나이가 지금 답하지 않아요 ({last}). 잠시 뒤 다시 해 주세요")


def _parse_array(text):
    """제미나이 답에서 JSON 배열을 꺼낸다. 형식이 조금 깨졌으면 { } 항목을 하나씩 살려 낸다 (오류를 내지 않음)."""
    text = text or ""
    for cand in (text, (re.search(r"\[.*\]", text, re.S) or [None])[0]):
        if not cand:
            continue
        try:
            arr = json.loads(cand)
            if isinstance(arr, list):
                return arr
        except (json.JSONDecodeError, TypeError):
            pass
    out = []
    for m in re.finditer(r"\{[^{}]*\}", text):     # 깨진 배열 속에서 멀쩡한 항목만
        try:
            out.append(json.loads(m.group(0)))
        except json.JSONDecodeError:
            pass
    return out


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
        except GeminiQuota as e:
            failed = e
            break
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


# ---------------- 짧은 글 (중등 독해) ----------------

_TOKEN = re.compile(r"[A-Za-z0-9]+(?:['’,\-.][A-Za-z0-9]+)*")
Q_MAIN = ("[요지]", "[주제]", "[제목]")
Q_DETAIL = ("[내용 일치]", "[내용 불일치]", "[어휘]")


def _tokens(en: str):
    """앱의 '단어 뜻' 칸과 같은 방식으로 영어 문장을 단어로 나눈다 (300,000 처럼 숫자 쉼표는 한 단어)"""
    return _TOKEN.findall(en.replace(" / ", " "))


def _passage_prompt(avoid_titles, vocab):
    titles = "\n".join(f"- {t}" for t in avoid_titles)
    words = ", ".join(vocab)
    return (
        "중학생이 영어 독해를 연습하는 앱에 넣을 짧은 영어 글 1편을 만들어 줘.\n"
        "내용 규칙 (가장 중요):\n"
        "1. 누구나 확인할 수 있는 확실한 사실이나 일상 이야기·의견 글만. 지어낸 연구·통계·인용 금지"
        " ('한 연구에 따르면' 같은 말 금지). 연도·숫자·사람 이름은 널리 알려진 것만, 자신 없으면 쓰지 말 것.\n"
        "2. 무섭거나 슬프거나 학생에게 맞지 않는 내용, 정치·종교, 상표·연예인 이름 금지.\n"
        f"3. 아래 글들과 주제가 겹치지 않게:\n{titles}\n"
        f"4. 가능하면 다음 단어 중 2~4개를 자연스럽게 쓰기: {words}\n"
        "형식 규칙:\n"
        "5. 영어 문장 6~8개, 문장마다 8~16단어, 중학교 2~3학년 수준.\n"
        "6. en: 영어 문장을 의미 덩어리로 ' / '(띄어쓰기-슬래시-띄어쓰기)로 끊기. 덩어리 3~7개.\n"
        "7. ko: en 덩어리와 같은 개수·같은 순서로 덩어리별 직역을 ' / '로 끊기 (영어 어순 그대로).\n"
        "8. full: 자연스러운 우리말 완성 해석 한 문장.\n"
        "9. w: 문장의 모든 영어 단어를 나온 순서대로 [단어, 이 문장에서의 뜻] 으로. 문장부호 빼고, 철자 그대로.\n"
        "10. ord: full(완성 해석)에 덩어리 뜻이 나오는 순서 (덩어리 번호 0부터, 모든 번호를 한 번씩). 우리말은 동사가 맨 뒤라"
        " 보통 영어 순서와 다름 — 예: 'I / met / my friend / at the park' → '나는 공원에서 친구를 만났다' → [0,3,2,1].\n"
        "11. why: 이 문장의 구조나 글 흐름을 우리말 한두 문장으로 쉽게 설명.\n"
        "12. qs: 문제 2개, 보기 5개씩, a 는 정답 보기 번호(0부터), x 는 '근거: 본문 문장' 형식 해설.\n"
        "    첫 문제는 [요지]/[주제]/[제목] 중 하나, 둘째 문제는 [내용 일치]/[내용 불일치]/[어휘] 중 하나로 q 맨 앞에 표시.\n"
        "    정답은 본문만 보고 하나로 정해져야 하고, 오답은 본문과 분명히 달라야 함.\n"
        "13. words: 글에서 중요한 단어 4~5개 {en, ko(글 속 뜻)}.\n"
        "14. title: 영어 제목, tk: 우리말 제목.\n"
        "출력: JSON 객체 하나만. 예:\n"
        '{"title":"Why We Yawn","tk":"우리는 왜 하품을 할까","sents":[{"en":"Everyone / yawns / when they are tired.",'
        '"ko":"모든 사람은 / 하품한다 / 그들이 피곤할 때","full":"모든 사람은 피곤할 때 하품을 한다.",'
        '"w":[["Everyone","모든 사람"],["yawns","하품하다"],["when","~할 때"],["they","그들이"],["are","~이다"],["tired","피곤한"]],'
        '"ord":[0,2,1],"why":"when 이 이끄는 덩어리가 \'언제\'를 알려 줘요."}],'
        '"qs":[{"q":"[주제] 이 글의 주제로 가장 적절한 것은?","o":["…","…","…","…","…"],"a":0,"x":"근거: …"}],'
        '"words":[{"en":"yawn","ko":"하품하다"}]}'
    )


def _clean_passage(p, rng, bad=None):
    """제미나이 답 → 앱 형식의 글. 앱에서 깨질 부분이 있으면 None. 자세히 보기 칸(w·ord)이 어긋나면 그 칸만 뺀다."""
    bad = bad if bad is not None else []
    if not isinstance(p, dict):
        bad.append("답이 JSON 객체가 아님")
        return None
    title, tk = str(p.get("title", "")).strip(), str(p.get("tk", "")).strip()
    raw = p.get("sents")
    if not title or not tk or not isinstance(raw, list) or not 4 <= len(raw) <= 12:
        bad.append(f"제목 또는 문장 수가 맞지 않음 (문장 {len(raw) if isinstance(raw, list) else '없음'})")
        return None
    sents = []
    for s in raw:
        if not isinstance(s, dict):
            bad.append("문장 형식이 아님")
            return None
        en = re.sub(r"\s*/\s*", " / ", str(s.get("en", "")).strip())
        ko = re.sub(r"\s*/\s*", " / ", str(s.get("ko", "")).strip())
        full = str(s.get("full", "")).strip()
        ce = [c for c in en.split(" / ") if c.strip()]
        ck = [c for c in ko.split(" / ") if c.strip()]
        if not ce or len(ce) != len(ck) or not full:
            bad.append(f"덩어리 수가 다름: 영어 {len(ce)} · 우리말 {len(ck)} ({item_en[:40] if (item_en := en) else ''})")
            return None
        item = {"en": " / ".join(c.strip() for c in ce), "ko": " / ".join(c.strip() for c in ck), "full": full}
        toks = _tokens(item["en"])
        w = s.get("w")
        if isinstance(w, list) and all(isinstance(x, list) and len(x) == 2 for x in w):
            got = [(str(a).strip(), str(b).strip()) for a, b in w]
            if [a for a, _ in got] == toks and all(b for _, b in got):
                item["w"] = [[a, b] for a, b in got]
            else:   # 순서·철자가 어긋나면 뜻 사전으로 다시 맞춘다
                mean = {a.lower(): b for a, b in got if a and b}
                if toks and all(t.lower() in mean for t in toks):
                    item["w"] = [[t, mean[t.lower()]] for t in toks]
        o = s.get("ord")
        if isinstance(o, list) and len(ce) > 1 and all(isinstance(x, int) for x in o) \
                and sorted(o) == list(range(len(ce))) and (len(ce) < 3 or o != list(range(len(ce)))):
            # 덩어리 3개 이상인데 영어 순서 그대로면 거의 늘 틀린 답(우리말은 동사가 뒤로 감) → 그 칸만 뺀다
            item["ord"] = o
        why = str(s.get("why", "")).strip()
        if why:
            item["why"] = why[:200]
        sents.append(item)
    qs = []
    for q in p.get("qs") or []:
        if not isinstance(q, dict):
            continue
        text = str(q.get("q", "")).strip()
        opts = [str(x).strip() for x in (q.get("o") or [])]
        a = q.get("a")
        if not text.startswith(Q_MAIN + Q_DETAIL) or len(opts) != 5 or not all(opts) \
                or len(set(opts)) != 5 or not isinstance(a, int) or not 0 <= a < 5:
            continue
        right = opts[a]
        rng.shuffle(opts)       # 제미나이는 정답을 앞쪽에 두는 버릇이 있어 섞는다
        qs.append({"q": text, "o": opts, "a": opts.index(right), "x": str(q.get("x", "")).strip()})
    if len(qs) < 2:
        bad.append(f"형식이 맞는 문제가 {len(qs)}개뿐")
        return None
    words = []
    body = " ".join(_tokens(" ".join(s["en"] for s in sents))).lower()
    for w in p.get("words") or []:
        if isinstance(w, dict):
            en, ko = str(w.get("en", "")).strip(), str(w.get("ko", "")).strip()
            if en and ko and en.lower().split()[0][:4] in body:
                words.append({"en": en, "ko": ko})
    return {"title": title, "tk": tk, "sents": sents, "qs": qs[:3], "words": words[:6]}


def passages(n, avoid_titles, vocab, key, model=None, progress=None):
    """짧은 글 n편 만들기 → (글 목록, 모델, 실패 수). 형식 검사를 통과한 글만 돌려준다."""
    import random
    rng = random.Random()
    models = ranked_models(key)
    if model in models:
        models.remove(model)
        models.insert(0, model)
    out, fails, last = [], 0, None
    reasons = []
    avoid = list(avoid_titles)
    for i in range(n):
        if progress:
            progress(i, n)
        pick = rng.sample(list(vocab), min(15, len(vocab))) if vocab else []
        try:
            text, model = _generate(key, models, _passage_prompt(avoid, pick), 0.7)
        except GeminiQuota as e:
            fails, last = fails + (n - i), e
            break
        except GeminiError as e:
            fails, last = fails + 1, e
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", text, re.S)
            try:
                obj = json.loads(m.group(0)) if m else None
            except json.JSONDecodeError:
                obj = None
        why = []
        p = _clean_passage(obj, rng, why)
        if p is not None and p["title"].lower() in {t.lower() for t in avoid}:
            p, why = None, ["이미 있는 제목"]
        if p is None:
            fails += 1
            reasons.append(why[0] if why else "알 수 없음")
            continue
        out.append(p)
        avoid.append(p["title"])
    if last and not out:
        raise last
    return out, model, fails, reasons


# ---------------- 예문 (초등 배우기 화면에 보여 줄 한 줄) ----------------

def _example_prompt(pairs, vocab=None):
    lines = "\n".join(f"- {en} = {ko}" for en, ko in pairs)
    known = ""
    if vocab:
        known = ("0. 예문의 다른 단어는 아이가 이미 배운 아래 단어나 아주 쉬운 기본 단어(I, my, a, the, is, big, red, dog 같은 것)만 쓰기."
                 " 어려운 단어(sky, wear, pencil 같은 것도 목록에 없으면 피하기)는 쓰지 말기.\n"
                 "   아이가 배운 단어: " + ", ".join(sorted(set(vocab))[:600]) + "\n")
    return (
        "초등학교 3학년 아이가 영어 단어 카드에서 볼 아주 쉬운 예문을 단어마다 하나씩 만들어 줘.\n"
        "규칙:\n" + known +
        "1. en: 3~7단어의 짧고 쉬운 영어 문장. 주어진 뜻으로 쓰고, 단어 철자를 그대로 넣기 (복수 -s 정도만 허용).\n"
        "2. 아이 생활(가족·학교·동물·놀이·음식) 속 밝은 내용. 무섭거나 슬픈 내용, 상표·연예인 이름 금지.\n"
        "3. 문법이 맞는 자연스러운 영어. 첫 글자는 대문자, 끝은 . ! ? 중 하나.\n"
        "4. ko: 아이가 알아듣는 자연스러운 우리말 해석 (반말 '~해', '~야'). 맞춤법을 지키고, 단어는 주어진 뜻으로 옮기기"
        " (예: fan=부채면 '선풍기'가 아니라 '부채').\n"
        "5. 단어가 다른 단어의 일부로만 나오면 안 됨 (ice 예문에 ice cream 금지). 약·아픔 같은 단어도 아이에게 안전하고 밝은 문장으로.\n"
        "출력: JSON 배열만. 예: [{\"word\":\"dog\",\"en\":\"I have a big dog.\",\"ko\":\"나는 큰 개가 있어.\"}]\n"
        f"단어:\n{lines}"
    )


def _has_word(sentence: str, word: str) -> bool:
    toks = [t.lower() for t in re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", sentence)]
    w = word.lower().strip()
    if " " in w:     # ice cream 처럼 띄어 쓴 단어
        return w in " ".join(toks)
    return any(t in (w, w + "s", w + "es") or (w.endswith("y") and t == w[:-1] + "ies") for t in toks)


def examples(pairs, key, model=None, vocab=None):
    """pairs: [(영어, 뜻)] → {영어(소문자): {"en": 예문, "ko": 해석}}. 단어가 안 들어간 예문 등은 빠진다."""
    seen = set()
    pairs = [(en.strip(), ko.strip()) for en, ko in pairs
             if en.strip() and en.strip().lower() not in seen and not seen.add(en.strip().lower())]
    if not pairs:
        return {}, model
    models = ranked_models(key)
    if model in models:
        models.remove(model)
        models.insert(0, model)
    out, failed = {}, None
    for i in range(0, len(pairs), BATCH):
        chunk = pairs[i:i + BATCH]
        try:
            text, model = _generate(key, models, _example_prompt(chunk, vocab), 0.4)
        except GeminiQuota as e:
            failed = e
            break               # 오늘 한도 끝 → 남은 묶음은 다음에
        except GeminiError as e:
            failed = e
            continue
        asked = {en.lower(): en for en, _ in chunk}
        for item in _parse_array(text):
            if not isinstance(item, dict):
                continue
            w = str(item.get("word", "")).strip().lower()
            en = re.sub(r"\s+", " ", str(item.get("en", "")).strip())
            ko = re.sub(r"\s+", " ", str(item.get("ko", "")).strip())
            n = len(en.split())
            if w in asked and ko and 2 <= n <= 9 and len(en) <= 60 and len(ko) <= 40 \
                    and en[:1].isupper() and en[-1:] in ".!?" and _has_word(en, asked[w]):
                out[w] = {"en": en, "ko": ko}
    if failed and not out:
        raise failed
    return out, model
