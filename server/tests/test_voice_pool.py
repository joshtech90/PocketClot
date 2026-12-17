import asyncio
import hashlib
import json
import os
import tempfile

import httpx
import pytest

os.environ.setdefault("SERVER_TOKEN", "x" * 40)
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pc-test-data-"))

from pocket_claude import server, voice, voice_pool

TOKEN = "a" * 40


@pytest.fixture
def policy(tmp_path, monkeypatch):
    path = tmp_path / "policy"
    path.write_text(json.dumps({"keys": ["gsk_one", "gsk_two"], "users": ["owner"],
                                "clients": {hashlib.sha256(TOKEN.encode()).hexdigest(): "client"}}))
    path.chmod(0o600)
    monkeypatch.setenv("VOICE_POOL_FILE", str(path))
    for name in ("_rest", "_starts", "_windows"):
        monkeypatch.setattr(voice_pool, name, {})
    return path


def test_isolation(policy):
    assert voice_pool.user_keys("owner", "gsk_one") == "gsk_one gsk_two"
    assert voice_pool.user_keys("owner", "") == ""
    assert voice_pool.user_keys("other", "gsk_personal") == "gsk_personal"
    assert voice_pool.split_keys("a,b a;c") == ["a", "b", "c"]
    policy.chmod(0o604)
    assert not voice_pool.load_policy()
    policy.chmod(0o600)
    policy.write_text(json.dumps(dict(voice_pool.load_policy(), users="owner")))
    assert voice_pool.user_keys("own", "a") == "a"


def test_audio_only(policy, monkeypatch):
    seen = []
    async def send(self, url, *, headers, files, data):
        assert url == voice.GROQ_TRANSCRIBE_URL
        assert files["file"][1] == b"audio"
        seen.append(headers["Authorization"])
        if seen[-1] == "Bearer gsk_one":
            return httpx.Response(429, headers={"Retry-After": "45"})
        return httpx.Response(200, json={"text": "OK", "words": [], "extra": "private"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url="http://test") as client:
            post = client.post
            monkeypatch.setattr(httpx.AsyncClient, "post", send)
            async def invoke(token):
                return await post("/v1/audio/transcriptions",
                                  headers={"Authorization": "Bearer " + token},
                                  files={"file": ("file.mp3", b"audio")},
                                  data={"response_format": "verbose_json"})
            assert (await invoke("b" * 40)).status_code == 401
            assert not seen
            for _ in range(3):
                assert (await invoke(TOKEN)).json() == {"text": "OK", "words": []}
            assert seen == ["Bearer gsk_one"] + ["Bearer gsk_two"] * 3
    asyncio.run(run())


def test_exhaustion(policy, monkeypatch):
    calls = []
    async def send(self, *args, **kwargs):
        calls.append(1)
        return httpx.Response(403, text="private")
    monkeypatch.setattr(httpx.AsyncClient, "post", send)
    for _ in range(2):
        with pytest.raises(voice.VoiceTranscribeError) as err:
            asyncio.run(voice.transcribe(audio_bytes=b"audio", filename="test.mp3",
                                         content_type="audio/mpeg", api_key="one two",
                                         whisper_lang="de", bias_prompt=""))
        assert "private" not in str(err.value)
    assert len(calls) == 2


def test_mixed_limit_and_silence(policy, monkeypatch):
    codes = iter([429, 401, 200])
    async def send(self, *args, **kwargs):
        return httpx.Response(next(codes), json={"text": ""})
    monkeypatch.setattr(httpx.AsyncClient, "post", send)
    kwargs = dict(audio_bytes=b"audio", filename="test.mp3", content_type="audio/mpeg",
                  whisper_lang="de", bias_prompt="", allow_empty=True)
    with pytest.raises(voice.VoiceLimitError):
        asyncio.run(voice.transcribe(api_key="one two", **kwargs))
    assert asyncio.run(voice.transcribe(api_key="three", **kwargs)) == ""
