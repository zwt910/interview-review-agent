import asyncio
import json
import threading
import time

from prompts import load_prompt
from src.models.schemas import ResumeSummary
from src.services import context_compress
from src.storage.session_store import SessionStore
from src.utils.request_context import (
    clear_context,
    get_request_id,
    get_session_id,
    set_request_id,
    set_session_id,
)


def test_async_context_compression_runs_independent_parts_in_parallel(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    meta = store.create(position="产品经理")
    state = {"active": 0, "maximum": 0}
    guard = threading.Lock()

    def compress(value, *, position, client):
        with guard:
            state["active"] += 1
            state["maximum"] = max(state["maximum"], state["active"])
        time.sleep(0.15)
        with guard:
            state["active"] -= 1
        return (value if isinstance(value, str) else "压缩简历"), "semantic"

    monkeypatch.setattr(context_compress, "_compress_resume", compress)
    monkeypatch.setattr(context_compress, "_compress_jd", compress)
    monkeypatch.setattr(context_compress, "_compress_notes", compress)

    result = asyncio.run(context_compress.load_or_build_analysis_context_async(
        store,
        meta.session_id,
        resume_summary=ResumeSummary(highlights=["压缩简历"]),
        job_description="岗位职责",
        resume_notes="补充说明",
        position="产品经理",
        client=object(),
    ))

    assert state["maximum"] == 3
    assert result.resume_json == "压缩简历"
    assert result.job_description == "岗位职责"
    assert result.resume_notes == "补充说明"
    assert (store.artifacts_dir(meta.session_id) / context_compress.ARTIFACT_RESUME).is_file()


def test_async_context_matches_sync_and_reuses_all_cached_parts(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    calls = []

    def resume(value, *, position, client):
        calls.append("resume")
        return "压缩简历", "semantic"

    def text(value, *, position, client):
        calls.append(value)
        return value, "semantic"

    monkeypatch.setattr(context_compress, "_compress_resume", resume)
    monkeypatch.setattr(context_compress, "_compress_jd", text)
    monkeypatch.setattr(context_compress, "_compress_notes", text)
    kwargs = dict(
        resume_summary=ResumeSummary(highlights=["原始简历"]),
        job_description="岗位职责",
        resume_notes="补充说明",
        position="产品经理",
        client=object(),
    )
    sync_meta = store.create(position="产品经理")
    async_meta = store.create(position="产品经理")
    sync_pack = context_compress.load_or_build_analysis_context(
        store, sync_meta.session_id, **kwargs,
    )
    async_pack = asyncio.run(context_compress.load_or_build_analysis_context_async(
        store, async_meta.session_id, **kwargs,
    ))
    assert async_pack == sync_pack
    assert calls.count("resume") == 2
    assert calls.count("岗位职责") == 2
    assert calls.count("补充说明") == 2

    def should_not_run(*args, **kwargs):
        raise AssertionError("缓存命中时不应再次压缩")

    monkeypatch.setattr(context_compress, "_compress_resume", should_not_run)
    monkeypatch.setattr(context_compress, "_compress_jd", should_not_run)
    monkeypatch.setattr(context_compress, "_compress_notes", should_not_run)
    cached = asyncio.run(context_compress.load_or_build_analysis_context_async(
        store, async_meta.session_id, **kwargs,
    ))
    assert cached == context_compress.AnalysisContextPack(
        "压缩简历", "岗位职责", "补充说明", "cached", "cached", "cached",
    )


def test_parallel_compression_preserves_request_context(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    meta = store.create(position="产品经理")

    def seen(*args, **kwargs):
        return f"{get_request_id()}|{get_session_id()}", "semantic"

    monkeypatch.setattr(context_compress, "_compress_resume", seen)
    monkeypatch.setattr(context_compress, "_compress_jd", seen)
    monkeypatch.setattr(context_compress, "_compress_notes", seen)
    set_request_id("request-1")
    set_session_id(meta.session_id)
    try:
        result = asyncio.run(context_compress.load_or_build_analysis_context_async(
            store,
            meta.session_id,
            resume_summary=ResumeSummary(highlights=["简历"]),
            job_description="JD",
            resume_notes="注释",
            position="产品经理",
            client=object(),
        ))
    finally:
        clear_context()
    expected = f"request-1|{meta.session_id}"
    assert result.resume_json == expected
    assert result.job_description == expected
    assert result.resume_notes == expected


def _sample_summary() -> ResumeSummary:
    return ResumeSummary(
        basic={
            "姓名": "张三",
            "求职意向": "后端开发",
            "联系方式": "13812348000",
            "邮箱": "zhangsan@example.com",
        },
        experiences=[
            {
                "公司": "甲公司",
                "职位": "后端工程师",
                "时间": "2019.06-2024.03",
                "成果": "张三把 QPS 从 200 提升到 1200",
            }
        ],
        projects=[
            {"名称": f"项目{i}", "时间": f"202{i}.01-202{i}.06", "成果": f"耗时下降 {10 + i}%"}
            for i in range(5)
        ],
    )


def test_resume_compress_prompt_keeps_facts_and_omits_personal_info():
    text = load_prompt("context_compress_resume")
    assert "不要因为某段经历看起来与岗位关系远就删掉它" in text
    assert "数字、单位、公司名、项目名、时间一律保留" in text
    assert "禁止出现姓名、手机号、座机、邮箱" in text
    assert "一半" not in text


def test_short_resume_compression_keeps_facts_and_drops_personal_info():
    summary = _sample_summary()
    full = context_compress.resume_summary_to_json_str(summary)
    assert len(full) <= 1200

    class ExplodingClient:
        def chat(self, *args, **kwargs):
            raise AssertionError("短简历不应调用模型")

    text, source = context_compress._compress_resume(
        summary, position="后端开发", client=ExplodingClient(),
    )
    payload = json.loads(text)

    assert source == "programmatic"
    assert payload["基本信息"]["求职意向"] == "后端开发"
    assert "姓名" not in payload["基本信息"]
    assert "联系方式" not in payload["基本信息"]
    assert "邮箱" not in payload["基本信息"]
    assert [item["名称"] for item in payload["项目"]] == [f"项目{i}" for i in range(5)]
    assert payload["工作经历"][0]["公司"] == "甲公司"
    assert payload["工作经历"][0]["时间"] == "2019.06-2024.03"
    assert "1200" in payload["工作经历"][0]["成果"]
    assert "张三" not in text
    assert "13812348000" not in text
    assert "zhangsan@example.com" not in text


def test_semantic_resume_compression_strips_personal_info_from_model_output():
    summary = _sample_summary()
    summary.highlights = ["补充说明" * 400]
    full = context_compress.resume_summary_to_json_str(summary)
    assert len(full) > 1200

    class FakeClient:
        def __init__(self):
            self.prompt = ""

        def chat(self, prompt, **kwargs):
            self.prompt = prompt
            return json.dumps({
                "基本信息": {"姓名": "张三", "求职意向": "后端开发", "邮箱": "zhangsan@example.com"},
                "项目": [{
                    "名称": "结算系统",
                    "name": "结算系统",
                    "成果": "张三把成功率做到 99.2%，联系 zhangsan@example.com，手机 13812348000",
                }],
                "工作经历": [{"公司": "甲公司", "时间": "2019.06-2024.03", "成果": "QPS 从 200 提升到 1200"}],
            }, ensure_ascii=False)

    client = FakeClient()
    text, source = context_compress._compress_resume(
        summary, position="后端开发", client=client,
    )
    payload = json.loads(text)

    assert source == "semantic"
    assert "张三" not in client.prompt
    assert "13812348000" not in client.prompt
    assert "不要因为某段经历看起来与岗位关系远就删掉它" in client.prompt
    assert payload["基本信息"] == {"求职意向": "后端开发"}
    assert payload["项目"][0]["名称"] == "结算系统"
    assert payload["项目"][0]["name"] == "结算系统"
    assert "99.2%" in payload["项目"][0]["成果"]
    assert payload["工作经历"][0]["时间"] == "2019.06-2024.03"
    assert "1200" in payload["工作经历"][0]["成果"]
    assert "张三" not in text
    assert "13812348000" not in text
    assert "zhangsan@example.com" not in text


def test_cached_resume_compression_is_scrubbed_before_reuse(tmp_path):
    store = SessionStore(tmp_path)
    meta = store.create(position="后端开发")
    store.save_text_artifact(
        meta.session_id,
        context_compress.ARTIFACT_RESUME,
        json.dumps({
            "基本信息": {"姓名": "李四", "求职意向": "产品"},
            "项目": [{"名称": "增长实验", "成果": "转化率 3.5%，电话 13900001111"}],
        }, ensure_ascii=False),
    )

    class ExplodingClient:
        def chat(self, *args, **kwargs):
            raise AssertionError("缓存命中时不应调用模型")

    pack = context_compress.load_or_build_analysis_context(
        store,
        meta.session_id,
        resume_summary=ResumeSummary(basic={"姓名": "李四", "求职意向": "产品"}),
        position="产品",
        client=ExplodingClient(),
    )
    saved = (store.artifacts_dir(meta.session_id) / context_compress.ARTIFACT_RESUME).read_text(encoding="utf-8")

    assert pack.resume_source == "cached"
    assert "李四" not in pack.resume_json
    assert "13900001111" not in pack.resume_json
    assert "增长实验" in pack.resume_json
    assert "3.5%" in pack.resume_json
    assert "产品" in pack.resume_json
    assert saved == pack.resume_json


_NARRATIVE_PII = (
    "微信号 zhangsan_wx，QQ 99887766，住址朝阳区幸福路1号，年龄 28，性别男，"
    "生日 1996-01-01，身份证 110101199601011234"
)


def test_narrative_personal_info_is_removed_before_model_and_from_output():
    summary = ResumeSummary(
        basic={"姓名": "张三", "求职意向": "后端开发", "联系方式": "13812348000"},
        experiences=[{
            "公司": "甲公司",
            "职位": "后端工程师",
            "时间": "2019.06-2024.03",
            "成果": f"QPS 从 200 提升到 1200。{_NARRATIVE_PII}",
        }],
        projects=[{"名称": "结算系统", "name": "结算系统", "成果": "准确率 99.2%"}],
        highlights=["补充说明" * 400, _NARRATIVE_PII],
    )
    assert len(context_compress.resume_summary_to_json_str(summary)) > 1200

    class FakeClient:
        def __init__(self):
            self.prompt = ""

        def chat(self, prompt, **kwargs):
            self.prompt = prompt
            return json.dumps({
                "基本信息": {"求职意向": "后端开发"},
                "工作经历": [{
                    "公司": "甲公司",
                    "时间": "2019.06-2024.03",
                    "成果": f"QPS 1200。{_NARRATIVE_PII}",
                }],
                "项目": [{"名称": "结算系统", "name": "结算系统", "成果": "准确率 99.2%"}],
            }, ensure_ascii=False)

    client = FakeClient()
    text, source = context_compress._compress_resume(
        summary, position="后端开发", client=client,
    )
    payload = json.loads(text)

    assert source == "semantic"
    resume_part = client.prompt.rsplit("【简历摘要 JSON】", 1)[-1]
    for leaked in (
        "张三", "13812348000", "zhangsan_wx", "99887766", "朝阳区", "1号",
        "1996-01-01", "110101199601011234", "身份证",
    ):
        assert leaked not in resume_part
        assert leaked not in text
    assert "年龄" not in text
    assert "性别" not in text
    assert payload["工作经历"][0]["公司"] == "甲公司"
    assert payload["工作经历"][0]["时间"] == "2019.06-2024.03"
    assert "1200" in payload["工作经历"][0]["成果"]
    assert payload["项目"][0]["name"] == "结算系统"
    assert "99.2%" in payload["项目"][0]["成果"]


def test_model_failure_keeps_later_experiences():
    summary = ResumeSummary(
        basic={"求职意向": "后端开发"},
        experiences=[
            {
                "公司": f"公司{i}",
                "职位": "工程师",
                "时间": f"201{i}-202{i}",
                "成果": f"耗时下降 {i + 1}%",
            }
            for i in range(6)
        ],
        projects=[{"名称": f"项目{i}", "成果": f"准确率 {90 + i}%"} for i in range(6)],
        highlights=["补充说明" * 400],
    )

    class ExplodingClient:
        def chat(self, *args, **kwargs):
            raise RuntimeError("模型不可用")

    text, source = context_compress._compress_resume(
        summary, position="后端开发", client=ExplodingClient(),
    )
    payload = json.loads(text)

    assert source == "programmatic"
    assert [item["公司"] for item in payload["工作经历"]] == [f"公司{i}" for i in range(6)]
    assert [item["名称"] for item in payload["项目"]] == [f"项目{i}" for i in range(6)]
    assert payload["工作经历"][5]["时间"] == "2015-2025"
    assert "6%" in payload["工作经历"][5]["成果"]
    assert "95%" in payload["项目"][5]["成果"]
    assert "…" not in text


def test_overlong_semantic_result_keeps_every_project():
    summary = ResumeSummary(
        basic={"求职意向": "后端开发"},
        experiences=[{"公司": "甲公司", "职位": "工程师", "时间": "2019-2024", "成果": "QPS 1200"}],
        projects=[{"名称": "项目0", "成果": "提升 10%"}],
        highlights=["补充说明" * 400],
    )

    class HugeClient:
        def chat(self, prompt, **kwargs):
            return json.dumps({
                "求职意向": "后端开发",
                "工作经历": [
                    {
                        "公司": f"公司{i}",
                        "职位": "工程师",
                        "时间": f"201{i}-202{i}",
                        "成果": ("背景说明" * 600) + f" 提升 {i + 1}%",
                    }
                    for i in range(6)
                ],
                "项目": [
                    {"名称": f"项目{i}", "name": f"项目{i}", "成果": ("过程" * 600) + f" 准确率 {90 + i}%"}
                    for i in range(6)
                ],
            }, ensure_ascii=False)

    text, source = context_compress._compress_resume(
        summary, position="后端开发", client=HugeClient(),
    )
    payload = json.loads(text)

    assert source == "semantic"
    assert [item["公司"] for item in payload["工作经历"]] == [f"公司{i}" for i in range(6)]
    assert [item["时间"] for item in payload["工作经历"]] == [f"201{i}-202{i}" for i in range(6)]
    assert [item["名称"] for item in payload["项目"]] == [f"项目{i}" for i in range(6)]
    assert payload["项目"][5]["name"] == "项目5"
    assert "6%" in payload["工作经历"][5]["成果"]
    assert "95%" in payload["项目"][5]["成果"]
    assert "背景说明" not in text
    assert "…" not in text
