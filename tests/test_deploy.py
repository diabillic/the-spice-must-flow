import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def settings_read() -> set[str]:
    src = (ROOT / "spice_must_flow" / "config.py").read_text(encoding="utf-8")
    names = set(re.findall(r'_(?:get|int|float|list)\("([A-Z0-9_]+)"', src))
    names |= set(re.findall(r'"([A-Z][A-Z0-9_]+)"', "".join(re.findall(r"_together\(\[([^\]]*)\]", src))))
    return names - {"STATE_DIR"}


def test_every_setting_reaches_the_container():
    workflow = (ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    loop = re.search(r"for v in ([A-Z0-9_ ]+); do", workflow).group(1).split()
    missing = settings_read() - set(loop)
    assert not missing, f"read by config.py but never rendered into agent.env: {sorted(missing)}"


def test_every_setting_is_documented():
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    missing = {n for n in settings_read() if not re.search(rf"^#?\s*{n}=", example, re.M)}
    assert not missing, f"missing from .env.example: {sorted(missing)}"
