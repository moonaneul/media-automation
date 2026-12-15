from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which("node"), reason="requires node")
def test_mixed_bulletin_song_slots_and_review():
    parser = Path("src/media_automation/web/original/ui/notice-parser.js").resolve()
    subprocess.run(["node", "-e", r"""
const assert=require('node:assert/strict'), parser=require(process.argv[1]);
const parse=list=>parser.parseBulletin('찬양 : '+list+'\n<목장 말씀 나누기>');
for(const [list,last] of [['337, 430장, 주님 말씀하시면','주님 말씀하시면'],
                          ['79，337，382장','382장'],['찬송가 2장, 3장, 4장','4장']]){
 const {fields:f,songListMapped}=parse(list);
 assert.ok(songListMapped);
 assert.ok(f['별도 찬송'].value.endsWith('장'));
 assert.ok(f['봉헌 찬송'].value.endsWith('장'));
 assert.equal(f['결단 찬송'].value,last);
 assert.equal(f['시작 찬양 1'],undefined);
}
for(const list of ['1,,3','337, 430장','가,나,다','1,2,3,4','1,2,미정','1,2,제목 / 다른 곡']){
 const r=parse(list);
 assert.equal(r.songListMapped,false);
 assert.equal(r.fields['별도 찬송'],undefined);
 assert.ok(r.unknown.some(x=>x.includes('배정')));
}
const f=parser.parseBulletin('찬양: 337,430장,제목\n오전 예배 순서\n찬송\n11장\n봉헌찬송\n결단찬송\n다른 곡').fields;
assert.equal(f['별도 찬송'].value,'11장');
assert.equal(f['봉헌 찬송'].state,'NONE');
assert.equal(f['결단 찬송'].value,'다른 곡');
assert.equal(parser.parseBulletin('수요예배 말씀 담당자: 김예시 목사').fields['수요예배 말씀 담당자'].value,'김예시 목사');
""", str(parser)], check=True)
