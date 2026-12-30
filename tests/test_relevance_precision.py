"""Regression tests for require_match relevance precision (abstain on unknown queries)."""

import pytest

from sisyphus.memory.store import MemoryStore
from sisyphus.memory.refined import RefinedStore
from sisyphus.memory.retrieval import ContextRetriever


@pytest.fixture
def retriever(tmp_path):
    store = MemoryStore(base_path=tmp_path / "mem")
    refined = RefinedStore(base_path=tmp_path / "mem")
    store.create(title="DSH Electron 打包经验", type="lesson",
                 content="Electron 必须固定 43.0.0，43.9.2 过不了指纹检查", tags=["dsh", "electron"])
    store.create(title="用户偏好：中文沟通、TDD 小步迭代", type="user_preference",
                 content="用户使用中文沟通，偏好小步迭代 TDD，重视测试证据", tags=["偏好", "用户"])
    store.create(title="微信 bridge 僵尸进程修复", type="lesson",
                 content="bridge 进程残留导致卡死，kill 后重启", tags=["wechat", "bridge"])
    store.create(title="记忆系统 GitHub 地址", type="note",
                 content="https://github.com/Ask-Pillar/sisyphus", tags=["github", "repository"])
    return ContextRetriever(store, refined, subagent=None)


class TestRelevancePrecision:
    @pytest.mark.parametrize("query", [
        "用户对咖啡品牌的偏好",
        "用户的身份证号是多少",
        "公司内部的报销审批流程",
        "Kubernetes 集群的 etcd 备份路径",
        "2027 年世界杯在哪个城市举办",
        "用户最喜欢的编程字体",
        "量子引力波望远镜的校准参数",
    ])
    def test_generic_overlap_does_not_return_noise(self, retriever, query):
        assert retriever.retrieve(query, top_k=5, require_match=True) == []

    def test_specific_query_still_finds_target(self, retriever):
        results = retriever.retrieve("DSH 打包 Electron 版本", top_k=5, require_match=True)
        assert results and results[0][0].title == "DSH Electron 打包经验"

    def test_preference_query_still_finds_preference(self, retriever):
        results = retriever.retrieve("用户偏好什么样的迭代方式", top_k=5, require_match=True)
        assert results
        assert any("偏好" in m.title for m, _ in results)

    def test_bridge_query_still_finds_bridge(self, retriever):
        results = retriever.retrieve("微信 bridge 卡死怎么修", top_k=5, require_match=True)
        assert results and "bridge" in results[0][0].title

    def test_github_query_still_finds_repo(self, retriever):
        results = retriever.retrieve("记忆系统 GitHub 地址", top_k=5, require_match=True)
        assert results and results[0][0].title == "记忆系统 GitHub 地址"

    def test_partial_coverage_rejected_but_exact_kept(self, retriever):
        # Single generic CJK token ("流程") must not be enough to return memories.
        results = retriever.retrieve("内部流程", top_k=5, require_match=True)
        assert results == []
