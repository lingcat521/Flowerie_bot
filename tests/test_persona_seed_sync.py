"""内置描述升级（生产 PersonaManager._seed_builtins）：旧默认/空→升级；用户改过→不再覆盖。"""
from src.services.persona_manager import PersonaManager
from src.services.persona_presets import BUILTIN_PERSONAS

#: 生产升级映射覆盖的旧默认描述（硬编码固定历史值，不动态读取生产常量，
#: 否则生产映射被改坏时测试会跟着“自适应”继续通过）。
LEGACY_FLOWERIE_DESC = "官方内置：冬川花璃（小恶魔系青梅竹马）"


def _preset(pid):
    return next(p for p in BUILTIN_PERSONAS if p["id"] == pid)


class _Repo:
    """最小 persona 仓库桩：只实现 seed 用到的 get_persona / upsert_persona。"""

    def __init__(self, overrides=None):
        self.rows = {
            p["id"]: {**p, "builtin": True, "description": p["description"]}
            for p in BUILTIN_PERSONAS
        }
        for pid, desc in (overrides or {}).items():
            self.rows[pid]["description"] = desc
        self.upserts = []

    def get_persona(self, pid):
        row = self.rows.get(pid)
        return dict(row) if row is not None else None

    def upsert_persona(self, persona):
        self.upserts.append(dict(persona))
        self.rows[persona["id"]] = dict(persona)


def test_legacy_desc_upgraded():
    repo = _Repo({"flowerie": LEGACY_FLOWERIE_DESC})
    PersonaManager(repo)
    assert [p["id"] for p in repo.upserts] == ["flowerie"]
    updated = repo.upserts[0]
    assert updated["description"] == _preset("flowerie")["description"]
    assert updated["builtin"] is True
    assert updated["name"] == _preset("flowerie")["name"]
    assert repo.rows["flowerie"]["description"] == _preset("flowerie")["description"]


def test_empty_desc_upgraded():
    for empty in ("", None):
        repo = _Repo({"flowerie": empty})
        PersonaManager(repo)
        assert [p["id"] for p in repo.upserts] == ["flowerie"], empty
        assert repo.upserts[0]["description"] == _preset("flowerie")["description"]


def test_user_customized_not_touched():
    for custom in ("我的自定义描述（改过）", LEGACY_FLOWERIE_DESC + "改过"):
        repo = _Repo({"flowerie": custom})
        PersonaManager(repo)
        assert repo.upserts == [], custom
        assert repo.rows["flowerie"]["description"] == custom


def test_already_new_noop():
    preset = _preset("flowerie")
    repo = _Repo({"flowerie": preset["description"]})
    PersonaManager(repo)
    assert repo.upserts == []


def test_missing_builtin_is_seeded():
    repo = _Repo()
    del repo.rows["atri"]
    PersonaManager(repo)
    seeded = [p for p in repo.upserts if p["id"] == "atri"]
    assert len(seeded) == 1
    assert seeded[0]["builtin"] is True
    assert seeded[0]["description"] == _preset("atri")["description"]
    assert isinstance(seeded[0]["created_at"], float)
