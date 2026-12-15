"""A missing weekly role stays empty in the editor and progress counters."""
from pathlib import Path
import shutil
import subprocess

import pytest

UI = Path(__file__).resolve().parents[1] / "src/media_automation/web/original/ui/index.html"


@pytest.mark.skipif(not shutil.which("node"), reason="requires node")
def test_weekly_role_progress():
    source = UI.read_text(encoding="utf-8")
    assert "담임목사 기본값" not in source
    assert "이번 주에 확인한 이름과 직분" in source
    code = source[source.index("function inputStatus("):source.index("function nextEmptyField(")]
    subprocess.run(["node", "-e", code + """
const assert=require('node:assert/strict'), service='sunday';
for(const role of ['주일 인도자','설교자','수요예배 말씀 담당자']){
 assert.equal(inputStatus(role),'empty');
 assert.equal(inputStatus(role,{state:'UNSET'}),'empty');
 assert.equal(inputStatus(role,{state:'NONE'}),'none');
 assert.equal(inputStatus(role,{state:'VALUE',value:'이름'}),'done');
}
"""], check=True)
