"""Blinded dual-judge protocol (design section 8): two judges, model identity
and arm hidden, question-order shuffled, judge model MUST differ from the
system under test; a third different-model judge breaks ties.
The adapter supports OpenAI-compatible HTTP endpoints and a deterministic mock."""
import json
import random
import re
import urllib.parse
import urllib.request

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def strip_thinking(text):
    """Remove <think>...</think> blocks and unclosed trailing <think> scratchpads."""
    s = _THINK_RE.sub("", str(text or ""))
    if "<think>" in s.lower():
        idx = s.lower().find("<think>")
        s = s[:idx]
    return s.strip()


def _extract_json_object(text):
    clean = strip_thinking(text)
    try:
        obj = json.loads(clean)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", clean, re.DOTALL | re.IGNORECASE)
    if m:
        obj = json.loads(m.group(1))
        if isinstance(obj, dict):
            return obj
    start = clean.find("{")
    end = clean.rfind("}")
    if start != -1 and end > start:
        obj = json.loads(clean[start:end + 1])
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"Judge response did not contain a valid JSON object: {clean[:160]!r}")


def _validate_http_url(url):
    parts = urllib.parse.urlsplit(str(url or ""))
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Judge endpoint must be http(s): {url!r}")
    return url


class JudgeAdapter:
    """Wire to any OpenAI-compatible endpoint. cfg must carry model ids; the
    runner REFUSES TO START if a judge model equals the SUT model (self-bias
    ban is structural, not advisory)."""

    def __init__(self, cfg, mock=False):
        self.cfg = dict(cfg)
        self.mock = mock
        sut = self.cfg.get("sut_model")
        judges = [self.cfg.get("judge_a_model"), self.cfg.get("judge_b_model"), self.cfg.get("tiebreak_model")]
        if not mock:
            assert all(judges), "judge models required"
            assert sut not in judges, "SELF-JUDGING BANNED: judge model equals system-under-test"

    def _resolve_role(self, role):
        model_key = f"{role}_model"
        url_key = f"{role}_url"
        model = self.cfg.get(model_key)
        url = self.cfg.get(url_key) or self.cfg.get("endpoint")
        if not model or not url:
            raise ValueError(f"Missing model or endpoint URL for judge role {role!r}")
        return model, _validate_http_url(url)

    def score(self, item, seed, role="judge_a"):
        """item: {'questions':[...], 'output':..., 'source': (optional)}. Returns
        ({question_idx: bool}, meta). Order-shuffling: questions are shuffled per
        judge with a recorded seed (position-bias defense)."""
        questions = list(item["questions"])
        rng = random.Random(seed)
        order = list(range(len(questions)))
        rng.shuffle(order)
        if self.mock:
            return {q: True for q in order}, {"shuffled_order": order, "judge": "mock", "role": role}

        model, endpoint = self._resolve_role(role)
        chat_url = endpoint.rstrip("/")
        if not chat_url.endswith("/v1/chat/completions"):
            chat_url = chat_url + "/v1/chat/completions"

        numbered = "\n".join(
            f"{pos}: {questions[q_idx]}" for pos, q_idx in enumerate(order)
        )
        source_block = f"\n\nSOURCE DOCUMENT:\n{item['source']}" if item.get("source") else ""
        prompt = (
            "You are a blinded evaluation judge. Do NOT infer model identity.\n"
            "Score each binary rubric question (true = satisfied, false = not satisfied).\n"
            "Respond with ONLY a JSON object of the form "
            '{"answers": {"0": true, "1": false}} keyed by the numeric position shown.\n'
            f"{source_block}\n\n"
            f"CANDIDATE OUTPUT:\n{strip_thinking(item.get('output', ''))}\n\n"
            f"QUESTIONS:\n{numbered}\n"
        )
        payload = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": int(self.cfg.get("max_tokens", 512)),
            "messages": [{"role": "user", "content": prompt}],
        }
        headers = {"Content-Type": "application/json"}
        api_key = self.cfg.get(f"{role}_api_key") or self.cfg.get("api_key")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            chat_url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        timeout = float(self.cfg.get("timeout", 120))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = body["choices"][0]["message"].get("content") or ""
        parsed = _extract_json_object(content)
        ans_map = parsed.get("answers", parsed)
        if not isinstance(ans_map, dict):
            raise ValueError(f"Judge answers must be an object, got {type(ans_map).__name__}")

        scores = {}
        for pos, q_idx in enumerate(order):
            key = str(pos)
            if key not in ans_map and pos not in ans_map:
                raise ValueError(f"Judge omitted required question position {pos}")
            raw_val = ans_map[key] if key in ans_map else ans_map[pos]
            if not isinstance(raw_val, bool):
                raise ValueError(f"Judge answer for position {pos} must be bool, got {raw_val!r}")
            scores[q_idx] = raw_val
        meta = {
            "shuffled_order": order,
            "judge": model,
            "role": role,
            "raw_len": len(content),
        }
        return scores, meta


def adjudicate(a, b, tiebreak):
    """Majority of three (a, b, tiebreak) per question; disagreement rate
    reported (design: disagreement measured and adjudicated)."""
    disagree = sum(1 for q in a if a[q] != b[q])
    # a == b: that is already a 2-of-3 majority. a != b: the votes are 1-1,
    # so the tiebreak vote decides; no tiebreak vote counts as a fail.
    final = {q: a[q] if a[q] == b[q] else bool(tiebreak.get(q, False)) for q in a}
    return final, disagree / max(len(a), 1)
