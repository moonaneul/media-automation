"""Only explicit user choices may resolve a misspelled song title."""
from pathlib import Path
import subprocess

import pytest

from media_automation.web.original.onedrive import OneDrive
from media_automation.web.original.work_store import WorkStore

UI = Path('src/media_automation/web/original/ui').resolve()


def test_catalog_typos_and_exact_match_priority():
    subprocess.run(['node', '-e', r"""
const assert=require('node:assert/strict');
const {search}=require(process.argv[1]);
const songs=[
 {id:1,title:'은혜',aliases:['주의 은혜']},
 {id:2,title:'주 은혜임을'},
 {id:3,title:'새 노래',edition:'new',number:380}
];
for(const [query,id] of [['은해',1],['은혜ㅣ',1],['은혝',1],['혜은',1],['주의 은헤',1],
                         ['주 은임혜을',2],['주 은혜임',2],['주 은혜임믈',2]]){
 const result=search(query,songs);
 assert.equal(result.status,'suggest',query);
 assert.equal(result.candidates[0].id,id,query);
}
assert.equal(search(' 주-은혜 임을 '.normalize('NFD'),songs).status,'exact');
assert.equal(search('은해',[...songs,{id:4,title:'은해'}]).status,'exact');
assert.equal(search('은혜',[...songs,{id:5,title:'은 혜'}]).status,'choose');
assert.equal(search('주',songs).status,'missing');
assert.equal(search('전혀 다른 제목',songs).status,'missing');
assert.equal(search('380장',songs).status,'edition');
assert.equal(search('새찬송가 380장',songs).status,'exact');
assert.equal(search('구찬송가 380장',songs).status,'missing');
assert.equal(search('새찬송가 381장',songs).status,'missing');
assert.equal(search('찬양 12',[{title:'찬양 13'}]).status,'missing');
assert.equal(search('은해',Array(6).fill(songs[0])).candidates.length,3);
""", str(UI/'song-search.js')], check=True)


def test_typing_never_replaces_a_title_until_a_suggestion_is_chosen():
    html = (UI/'index.html').read_text()
    help_function = html[html.index('function updateSongHelp()'):html.index('function updateDiff()')]
    subprocess.run(['node', '-e', r"""
const assert=require('node:assert/strict'),SongSearch=require(process.argv[1]);
const record=()=>data, label='시작 찬양 1', service='wednesday', songField=true;
const savedAttachments=new Map(),iso=()=>'',day=()=>0,songCaption=s=>s.title;
const songCatalog=[{id:27,title:'은혜'}],cb={checked:false};
const node=(tag,text)=>({tag,text,setAttribute(){}});
const songHelp={items:[],append(item){this.items.push(item)},replaceChildren(){this.items=[]}};
let data,input,output,saves;
function markChanged(){saves++}
function updateDiff(){}
""" + help_function + r"""
for(output of ['ppt','pdf']){
 saves=0;input={value:'은헤',focus(){}};
 data={fields:{[label]:{state:'VALUE',value:input.value}},assetChoices:{[label]:'old-digest'}};
 updateSongHelp();
 assert.equal(saves,0);
 assert.equal(data.fields[label].value,'은헤');
 assert.equal(data.songChoices,undefined);
 songHelp.items.find(el=>el.tag==='button').onclick();
 assert.equal(saves,1);
 assert.equal(input.value,'은혜');
 assert.equal(data.fields[label].value,'은혜');
 assert.equal(data.songChoices[label],27);
 assert.equal(data.assetChoices[label],undefined);
 assert.equal(data.manualOverrides[label],true);
 assert(!songHelp.items.some(el=>el.tag==='button'));
}
""", str(UI/'song-search.js')], check=True)


@pytest.mark.parametrize('query, filename', [
    ('은해', '은혜_악보.pptx'),
    ('주 은임혜을', '주_은혜임을.mp4'),
    ('주은임을', '주 은혜임을.ppt'),
])
def test_source_typos_are_only_suggestions_after_exact_search_fails(tmp_path, monkeypatch, query, filename):
    drive = OneDrive(WorkStore(tmp_path/'work.db'))
    monkeypatch.setattr(drive, 'selected', lambda purpose: {'id':'chosen'})
    files = [{'id':'near','name':filename,'file':{}}]
    def children(folder, query=''):
        assert folder == 'chosen'
        return [] if query else files
    monkeypatch.setattr(drive, 'children', children)
    assert drive.list_selected('source', query=query) == [dict(files[0],suggested=True)]
    assert 'suggested' not in files[0]
    files.append({'id':'exact','name':query+'.pptx','file':{}})
    assert drive.list_selected('source', query=query) == [files[-1]]


def test_hymn_numbers_and_editions_are_not_fuzzy():
    name='새찬송가 380장.pptx'
    assert OneDrive._source_match('주 은혜임을.ppt', '주은혜임')
    assert not OneDrive._source_match(name,'38')
    assert not OneDrive._source_match(name,'구찬송가 380장')
    assert not OneDrive._similar_source_title(name,'381장')


def test_prefixes_rank_titles_before_aliases_and_preserve_exact_matches():
    subprocess.run(['node', '-e', r"""
const assert=require('node:assert/strict');
const {search}=require(process.argv[1]);
const catalog=[
 {id:1,title:'다른 제목',aliases:['주 은혜의 노래','주은혜']},
 {id:2,title:'주 은혜임을',aliases:['주은혜임을']},
 {id:3,title:'주 은혜 안에 거하는 기쁨'},
 {id:4,title:'처음부터 주 은혜가'}
];
for(const q of ['주 은','주은','주-은','주 은'.normalize('NFD')]){
 const result=search(q,catalog);
 assert.equal(result.status,'suggest');
 assert.equal(result.match,'prefix');
 assert.deepEqual(result.candidates.map(s=>s.id),[2,3,1]);
}
assert.equal(search('주',catalog).status,'missing');
assert.equal(search('주 은혜 안',catalog).candidates[0].id,3);
assert.equal(search('주 은혜임을',catalog).status,'exact');
assert.equal(search('새찬송가 38',[{title:'새찬송가 380장',edition:'new',number:380}]).status,'missing');
assert.equal(search('찬양 12',[{title:'찬양 123곡'}]).status,'missing');
const short={id:5,title:'주 은'};
const exact=search('주은',[...catalog,short],null,true);
assert.equal(exact.status,'exact');
assert.deepEqual(exact.candidates,[short]);
assert.deepEqual(exact.completions.map(s=>s.id),[2,3,1]);
assert.equal(search('주은',[...catalog,short]).completions,undefined);
assert.equal(search('주은',[...catalog,{id:6,title:'주 은빛'}]).candidates.length,3);
""", str(UI/'song-search.js')], check=True)


def test_prefix_selection_in_ppt_and_bulletin_inputs():
    html = (UI/'index.html').read_text()
    help_function = html[html.index('function updateSongHelp()'):html.index('function updateDiff()')]
    subprocess.run(['node', '-e', r"""
const assert=require('node:assert/strict'),SongSearch=require(process.argv[1]);
const label='봉헌 찬송',songField=true,service='sunday',savedAttachments=new Map();
const iso=()=>'',day=()=>0,songCaption=s=>s.title,cb={checked:false};
const songCatalog=[{id:1,title:'주 은혜임을'},{id:2,title:'주 은혜 안에서'}];
const node=(tag,text)=>({tag,text,setAttribute(){}});
const songHelp={items:[],append(item){this.items.push(item)},replaceChildren(){this.items=[]}};
let data,input,output,saves;
const record=()=>data,markChanged=()=>saves++,updateDiff=()=>{};
""" + help_function + r"""
for(output of ['ppt','pdf'])for(const query of ['주 은','ㅈㅇㅎ']){
 saves=0;
 input={value:query,matches:()=>true,focus(){}};
 data={fields:{[label]:{state:'VALUE',value:input.value}}};
 updateSongHelp();
 assert.equal(saves,0);
 assert.equal(data.songChoices,undefined);
 assert.equal(data.fields[label].value,query);
 const buttons=songHelp.items.filter(el=>el.tag==='button');
 assert.deepEqual(buttons.map(el=>el.text),['주 은혜임을','주 은혜 안에서']);
 buttons[1].onclick();
 assert.equal(input.value,'주 은혜 안에서');
 assert.equal(data.fields[label].value,input.value);
 assert.equal(data.songChoices[label],2);
 assert.equal(saves,1);
 assert(!songHelp.items.some(el=>el.tag==='button'));
}
""", str(UI/'song-search.js')], check=True)


def test_initials_are_ranked_suggestions_only():
    subprocess.run(['node', '-e', r"""
const assert=require('node:assert/strict');
const {search}=require(process.argv[1]);
const songs=[
 {id:1,title:'은혜 아니면'},
 {id:2,title:'은혜로다'},
 {id:3,title:'은혜',aliases:['ㅇㅎ','은 혜']},
 {id:4,title:'주 은혜임을'},
 {id:5,title:'다른 이름',aliases:['주만 바라볼지라','주만 바라볼찌라']},
 {id:6,title:'은혜의 강물이 흐르네'},
 {id:7,title:'꿈꾸는 아이들'}
];
for(const q of ['ㅇㅎ','ㅇ ㅎ','ᄋᄒ','ㅇ-ㅎ']){
 const result=search(q,songs);
 assert.equal(result.status,'suggest');
 assert.equal(result.match,'initials');
 assert.deepEqual(result.candidates.map(x=>x.id),[3,2,1]);
}
for(const [q,id] of [['ㅇㅎㄹ',2],['ㅇㅎㅇㄴ',1],['ㅈㅇㅎㅇㅇ',4],['ㅈㅁㅂ',5],['ㄲㄲ',7]]){
 const result=search(q,songs);
 assert.equal(result.status,'suggest');
 assert.deepEqual(result.candidates.map(x=>x.id),[id]);
}
assert.equal(search('ㅇ',songs).candidates.length,0);
assert.equal(search('ㅇㅋ',songs).candidates.length,0);
assert.equal(search('은혜',songs).status,'exact');
assert.equal(search('은해',songs).candidates[0].title,'은혜');
assert.equal(search('380장',songs).status,'edition');
""", str(UI/'song-search.js')], check=True)
