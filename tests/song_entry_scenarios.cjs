// Optional UI simulation. Run from the project root with Node 24 and jsdom 26.
// node tests/song_entry_scenarios.cjs
// All network requests are handled in memory. No credentials or production store are used.
// A fresh DOM keeps the simulated server records, like reopening the app after saving.
const {JSDOM,VirtualConsole}=require('jsdom'),fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const ui='src/media_automation/web/original/ui/';
let html=fs.readFileSync(ui+'index.html','utf8').replace(/<script src="\/?([\w.-]+\.js)"><\/script>/g,(_,f)=>'<script>'+fs.readFileSync(ui+f,'utf8')+'</script>');
const titles=['은혜','은혜로다','은혜 아니면','주 은혜임을','주만 바라볼지라','주만 의지해','동일곡','동일곡','새 곡','옛 곡'];
const songs=titles.map((title,i)=>({title,id:'s'+i,aliases:[],assets:[],...(i>=8?{number:380,edition:i===8?'new':'old'}:{})}));
songs[0].assets.push({digest:'e'.repeat(64),filename:'sample.pptx',eligible:false,local_file_present:true});
const db=new Map(),calls=[],errors=[],results=[],attachments=new Map();
let fail=false,delay=false,finish,delayUpload=false,completeUpload,attachmentGate;
function json(data,status=200){return new Response(JSON.stringify(data),{status})}
async function api(input,opts={}){
 const u=new URL(input,'https://example.invalid'),p=u.searchParams,k=p.get('service')+':'+p.get('date'),method=opts.method||'GET';
 calls.push([method,u.pathname,k]);
 switch(u.pathname){
 case '/api/mode':return json({shared:true,local_only:true,authenticated:true,password_required:false});
 case '/api/work':{
  const old=db.get(k)||{data:{},revision:0};
  if(method==='PUT'){if(fail)return json({error:'mock'},503);const body=JSON.parse(opts.body);if(body.revision!==old.revision)return json({current:old},409);db.set(k,{data:body.data,revision:old.revision+1});return json(db.get(k));}
  if(delay){delay=false;await new Promise(r=>finish=r);}
  return json(old);}
 case '/api/songs':return json({songs});
 case '/api/attachments':{
  if(method==='POST'){if(delayUpload)await new Promise(res=>completeUpload=res);const item={slot:p.get('slot'),digest:'d'.repeat(64),filename:p.get('filename'),conversion_status:'ready'};attachments.set(k,[item]);return json(item);}
  const response=json({attachments:attachments.get(k)||[]});
  if(attachmentGate)await attachmentGate;
  return response;}
 case '/api/onedrive/status':return json({connected:false});
 default:return json({error:'disabled'},404);
 }}
const wait=ms=>new Promise(r=>setTimeout(r,ms));
let w,d,app;
async function boot(){
 const vc=new VirtualConsole();vc.on('jsdomError',e=>errors.push(String(e.detail?.stack||e.stack).slice(0,350)));
 const dom=new JSDOM(html,{url:'https://example.invalid/',runScripts:'dangerously',virtualConsole:vc,beforeParse(w){
  Object.assign(w,{fetch:api,Request,Response,Headers,structuredClone,scrollTo(){},setInterval:()=>0,confirm:()=>true});
  w.HTMLElement.prototype.scrollIntoView=()=>{};
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true};
  w.HTMLDialogElement.prototype.close=function(){this.open=false};
 }});
 w=dom.window;d=w.document;app=w.MediaApp;await wait(65);
 if(errors.length)console.log(errors);
}
const one=q=>d.querySelector(q),all=q=>[...d.querySelectorAll(q)],field=l=>one('#form-groups [data-field-label="'+l+'"]'),inp=l=>field(l)?.querySelector('.entry-controls input:not([type="checkbox"])'),buttons=l=>[...field(l).querySelectorAll('[data-song-suggestion]')],labels=l=>buttons(l).map(b=>b.textContent);
const rec=()=>app.records[app.key()];
async function open(i){one('#back-to-dashboard').click();await wait(30);all('#dash-cards button')[i].click();await wait(45)}
function type(l,v,ime=false){const el=inp(l);el.focus();el.value=v;el.dispatchEvent(new w.InputEvent('input',{bubbles:true,isComposing:ime}));}
async function check(label,fn){try{await fn();results.push([label,'pass'])}catch(e){results.push([label,'FAIL',String(e.stack).slice(0,295)])}}
(async()=>{
await boot();const l='시작 찬양 1';
assert(app);assert.equal(all('#dash-cards button').length,4);
for(const [i,label,slot] of [[0,'수요',l],[1,'금요Zoom',l],[2,'주일PPT','봉헌 찬송'],[3,'주보PDF','결단 찬송']]){
 await check(label+' 초성→선택→저장',async()=>{
 await open(i);type(slot,'ㅇ',true);assert.equal(labels(slot).length,0);type(slot,'ㅇㅎ',true);assert.deepEqual(labels(slot),['은혜','은혜로다','은혜 아니면']);
 buttons(slot)[0].click();assert.equal(inp(slot).value,'은혜');assert.equal(rec().songChoices[slot],'s0');await wait(570);
 assert.equal(db.get(app.key()).data.fields[slot].value,'은혜');});
}
await check('주일 공통 항목',async()=>{assert.equal(inp('봉헌 찬송').value,'은혜');await open(2);assert.equal(inp('결단 찬송').value,'은혜')});
await check('다시 열기',async()=>{w.close();await boot();await open(0);assert.equal(inp(l).value,'은혜');assert.equal(rec().songChoices[l],'s0')});
await check('기존 선택 지우고 오타 후보',()=>{type(l,'은해');assert(!rec().songChoices[l]);assert(labels(l).includes('은혜'));buttons(l)[0].click()});
await check('이번 주 없음과 복구',()=>{const cb=field(l).querySelector('input[type=checkbox]');cb.click();assert.equal(labels(l).length,0);assert.equal(rec().fields[l].state,'NONE');cb.click();assert.equal(inp(l).value,'은혜')});
await check('공백만 입력했을 때 UNSET 저장 가능',()=>{type(l,'   ');assert.equal(rec().fields[l].state,'UNSET');assert.equal(rec().fields[l].value,'')});
await check('찬송가 새/구 선택',()=>{type(l,'380장');field(l).querySelector('.song-help button').click();assert.equal(rec().songEditions[l],'new');type(l,'구찬송가 380장');assert.equal(rec().songEditions[l],undefined);assert(field(l).textContent.includes('옛 곡'))});
await check('동명곡 선택 변경 시 원본 초기화',()=>{type(l,'동일곡');const opts=()=>[...field(l).querySelectorAll('.song-help button')];opts()[0].click();rec().assetChoices={[l]:'old-digest'};opts()[1].click();assert.equal(rec().songChoices[l],'s7');assert(!rec().assetChoices[l])});
await check('저장 실패 재시도',async()=>{fail=true;type(l,'주만');buttons(l)[0].click();await wait(570);assert(app.syncState(app.key()).dirty);fail=false;type(l,'주만 바라');buttons(l)[0].click();await wait(570);assert(!app.syncState(app.key()).dirty);assert.equal(db.get(app.key()).data.fields[l].value,'주만 바라볼지라')});
await check('금요 대면과 Zoom 분리',async()=>{await open(1);function mode(v){const option=all('.friday-mode-option')[v==='zoom'?0:1];option.click();assert.equal(one('#friday-mode').value,v);assert.equal(one('.friday-mode-option[aria-pressed=true]').textContent,option.textContent);}mode('in_person');type('찬양 1','ㅈㅁ');buttons('찬양 1')[0].click();mode('zoom');assert.equal(inp(l).value,'은혜');mode('in_person');assert.equal(inp('찬양 1').value,'주만 의지해');await wait(570)});
await check('지연된 업로드 후 다른 화면의 선택 보존',async()=>{
 await open(0);
 const k=app.key();rec().assetChoices={[l]:'old'};delayUpload=true;
 one('[data-tab=assets]').click();await wait(35);
 const el=one('#asset-list input[type=file]');
 Object.defineProperty(el,'files',{value:[new w.File(['sample'],'old.pptx')]});
 const pending=el.onchange();
 await wait(10);await open(2);const other=app.key();rec().assetChoices={[l]:'keep'};
 completeUpload();await pending;assert.equal(app.records[other].assetChoices[l],'keep');assert(!app.records[k].assetChoices[l]);await wait(570);
});
await check('직접 첨부한 뒤 곡명 교체',async()=>{
 await open(0);type(l,'ㅇㅎ');buttons(l)[0].click();assert.equal(rec().fields[l].value,'은혜');
 assert(!field(l).textContent.includes('원본 첨부됨'),'old attachment shown as valid after title change');
 await wait(570);
 assert.equal(db.get(app.key()).data.pendingAttachments[l],'d'.repeat(64));
 one('[data-tab=assets]').click();await wait(50);
 const reuse=all('#asset-list button').find(b=>b.textContent==='이 곡에 기존 원본 사용');
 assert(reuse&&!reuse.disabled);reuse.click();await wait(570);assert(!db.get(app.key()).data.pendingAttachments?.[l]);
});
await check('불러오기 전 입력 차단',async()=>{
 one('#back-to-dashboard').click();await wait(35);one('[data-week="1"]').click();await wait(50);
 delay=true;all('#dash-cards button')[1].click();await wait(40);
 const blocked=inp(l).disabled||!!inp(l).closest('[inert]')||!!inp(l).closest('fieldset:disabled');
 finish();await wait(40);assert(!inp(l).disabled&&!inp(l).closest('[inert]'));one('#back-to-dashboard').click();await wait(25);one('[data-week="0"]').click();await wait(35);assert(blocked,'can type before load');
});
await check('자료 연결에서 초성으로 검색한 뒤 해당 곡과 원본을 선택',async()=>{
 await open(2);type('별도 찬송','ㅇㅎ');one('[data-tab=assets]').click();await wait(40);
 const box=one('.inline-worship-source[data-song-label="별도 찬송"]');box.open=true;box.querySelector('button').click();await wait(45);
 const choice=[...box.querySelectorAll('button')].find(b=>b.textContent==='곡명과 원본 함께 적용');assert(choice);choice.click();await wait(570);
 assert.equal(rec().assetChoices['별도 찬송'],'e'.repeat(64));
 assert.equal(rec().fields['별도 찬송'].value,'은혜');assert.equal(rec().songChoices['별도 찬송'],'s0');
});
await check('동시 수정 충돌 보존',async()=>{await open(0);const k=app.key();db.get(k).revision++;type(l,'은혜로다');await wait(570);assert(app.syncState(k).conflict);assert.equal(rec().fields[l].value,'은혜로다');assert.equal(db.get(k).data.fields[l].value,'은혜')});
// Walk through a new week's editing flow with an isolated in-memory server.
w.close();db.clear();attachments.clear();delayUpload=false;fail=false;await boot();await open(0);
const keydown=(key,isComposing=false)=>d.activeElement.dispatchEvent(new w.KeyboardEvent('keydown',{key,isComposing,bubbles:true,cancelable:true}));
const focusedLabel=()=>d.activeElement.closest('[data-field-label]')?.dataset.fieldLabel;
const clickAction=(label,text)=>[...field(label).querySelectorAll('.song-help button')].find(b=>b.textContent===text).click();
await check('초성 추천에서 조합 중 방향키 무시, 두 번째 곡 선택, Esc 닫기',()=>{
 type(l,'ㅇㅎ');keydown('ArrowDown',true);assert.equal(d.activeElement,inp(l));
 const second=buttons(l)[1];keydown('ArrowDown');keydown('ArrowDown');assert.equal(d.activeElement,second);
 keydown('Enter');assert.equal(inp(l).value,second.textContent);assert.equal(d.activeElement,inp(l));
 type(l,'ㅇㅎ');keydown('ArrowUp');assert.equal(d.activeElement,buttons(l).at(-1));
 keydown('Escape');assert.equal(d.activeElement,inp(l));assert.equal(buttons(l).length,0);assert.equal(inp(l).value,'ㅇㅎ');
});
await check('곡명 입력 중 자료 화면 이동 없이 원본 첨부, 잘못된 형식 차단',async()=>{
 type(l,'미등록 테스트 곡');const picker=field(l).querySelector('input[type=file]');let clicks=0;
 picker.addEventListener('click',()=>clicks++);clickAction(l,'원본 첨부');assert.equal(clicks,1);
 assert.equal(app.tab,'content');assert.equal(picker.accept,'.ppt,.pptx');
 const pick=async name=>{Object.defineProperty(picker,'files',{configurable:true,value:[new w.File(['sample'],name)]});await picker.onchange();};
 await pick('sample.mp4');assert(!attachments.has(app.key()));await pick('sample.pptx');
 assert.equal(attachments.get(app.key())[0].slot,l);assert.equal(app.tab,'content');
 assert(field(l).textContent.includes('원본 첨부됨'));
});
await check('재수신한 안내문에서 바뀐 항목만 펼치고 수정값 반영',async()=>{
 const review=title=>{one('#open-notice').click();one('#notice-text').value='성경 본문: 단 1:8\n설교 제목: '+title;one('#parse-notice').click()};
 review('처음');one('#parse-review .primary').click();await wait(65);review('정정');
 const same=one('#parse-review details');assert(same&&!same.open);assert(same.textContent.includes('성경 본문'));
 assert(!same.textContent.includes('설교 제목'));one('#parse-review .primary').click();await wait(65);
 assert.equal(rec().fields['설교 제목'].value,'정정');assert.equal(rec().fields['성경 본문'].value,'단 1:8');
});
await check('입력 직후 제작, 저장 실패 시 중단하고 다시 누르면 저장 후 한 번만 요청',async()=>{
 const start=calls.length;fail=true;type('설교 제목','마지막 수정');one('[data-tab=result]').click();one('#build').click();
 const submit=one('#simulate-build');assert(!submit.disabled);await submit.onclick();
 assert(!calls.slice(start).some(c=>c[1]==='/api/build'));assert(one('#build-feedback').textContent.includes('저장'));assert(!submit.disabled);
 fail=false;const pending=submit.onclick();assert(submit.disabled);submit.click();await pending;
 assert.equal(db.get(app.key()).data.fields['설교 제목'].value,'마지막 수정');
 assert.equal(calls.slice(start).filter(c=>c[1]==='/api/build').length,1);
 one('#build-dialog').close();await wait(570);
});
await check('금요 Zoom 원본은 MP4로 안내하고 같은 이름의 두 번째 곡 검색 유지',async()=>{
 await open(1);const second='시작 찬양 2';type(l,'미등록 테스트 곡');type(second,'미등록 테스트 곡');
 assert.equal(field(second).querySelector('input[type=file]').accept,'.mp4');clickAction(second,'영상 찾기');
 const search=d.activeElement;assert.equal(search.type,'search');assert.equal(search.closest('[data-song-label]').dataset.songLabel,second);
 search.value='수정한 검색어';await wait(80);assert.equal(d.activeElement,search);assert.equal(search.value,'수정한 검색어');
 assert(search.closest('.asset-row').textContent.includes('영상 미연결'));
});
await check('제작 전 원본 누락 항목 구분, 이번 주 없음 제외, 원하는 곡으로 이동',async()=>{
 one('[data-tab=content]').click();
 const second='시작 찬양 2';
 field(l).querySelector('input[type=checkbox]').click();
 one('[data-tab=result]').click();one('#build').click();
 const root=one('#build-checks');
 assert(!root.textContent.includes(l));
 assert(root.textContent.includes('원본 확인이 필요한 곡 1개'));
 assert(root.querySelector('details')&&!root.querySelector('details').open);
 const go=all('#build-checks button').find(b=>b.textContent===second+' 원본 확인');
 go.click();await wait(80);
 assert(!one('#build-dialog').open);
 assert.equal(d.activeElement.closest('[data-song-label]').dataset.songLabel,second);
});
await check('다음 주로 이동해도 이전 주 곡과 첨부가 넘어오지 않음',async()=>{
 await wait(590);
 one('#back-to-dashboard').click();await wait(65);
 const next=all('[data-week]').find(b=>b.dataset.week==='1');
 const prev=all('[data-week]').find(b=>b.dataset.week==='-1');
 const current=app.key();
 next.click();await wait(75);all('#dash-cards button')[0].click();await wait(90);
 assert.notEqual(app.key().split(':')[1],current.split(':')[1]);
 assert.equal(inp(l).value,'');assert(!field(l).textContent.includes('원본 첨부됨'));
 one('#back-to-dashboard').click();await wait(45);prev.click();await wait(75);
 all('#dash-cards button')[0].click();await wait(90);
 assert.equal(inp(l).value,'미등록 테스트 곡');assert(field(l).textContent.includes('원본 첨부됨'));
});
await check('주일 인도자 입력으로 이동하고 이번 주 없음 건너뛰기, 한글 입력 중 Enter 무시',async()=>{
 await open(3);const issue='확정 주보 호수';field('1부 찬양 인도자').querySelector('input[type=checkbox]').click();
 type(issue,'13-49');keydown('Enter',true);assert.equal(focusedLabel(),issue);keydown('Enter');assert.equal(focusedLabel(),'주일 인도자');
 type('주일 인도자','예시');keydown('Enter');assert.equal(focusedLabel(),'2부 찬양 인도자');
 type('주일 인도자','');
 type('2부 찬양 인도자','테스트');field('2부 찬양 인도자').querySelector('.next-empty').click();assert.equal(focusedLabel(),'별도 찬송');
 const multi=one('#form-groups textarea');multi.focus();keydown('Enter');assert.equal(d.activeElement,multi);
});
await check('제작 전 두 번째 누락 항목을 선택해 바로 수정',async()=>{
 one('[data-tab=result]').click();one('#build').click();assert(one('#simulate-build').disabled);
 all('#build-checks button').find(b=>b.textContent==='설교 제목 입력').click();await wait(80);
 assert.equal(focusedLabel(),'설교 제목');assert(!one('#build-dialog').open);
});
await check('주보 검수 미확정 목록은 중복을 합치고 확인 버튼을 눌러도 유지',async()=>{
 Object.assign(rec().outputs.pdf,{fileId:'b'.repeat(32),layoutVersion:'__BULLETIN_VERSION__',generated:true,changed:false,complete:false,unresolved:['목장 제목','설교 제목','표어·고정 정보:확인 필요']});
 one('[data-tab=result]').click();one('#complete').click();
 assert.equal(all('#pdf-review-blockers button').length,1);assert(one('#pdf-review-blockers').textContent.includes('표어'));
 one('#pdf-review-blockers button').click();await wait(80);assert.equal(focusedLabel(),'설교 제목');
});
await wait(580);
await check('첨부 목록보다 곡명이 먼저 저장되어도 이전 파일 보류 및 명시적 재사용',async()=>{
 w.close();await boot();await open(0);
 const k=app.key(),digest=attachments.get(k)[0].digest;
 assert.equal(inp(l).value,'미등록 테스트 곡');
 w.close();
 let release;
 attachmentGate=new Promise(done=>release=done);
 try{
  await boot();await open(0);type(l,'새로 바뀐 곡');await wait(570);
  assert.equal(db.get(k).data.pendingAttachments[l],'*');
 }finally{release();attachmentGate=null;}
 await wait(600);
 assert.equal(db.get(k).data.pendingAttachments[l],digest);
 one('[data-tab=assets]').click();await wait(55);
 const row=one('.asset-row[data-song-label="시작 찬양 1"]');
 assert.equal(row.dataset.originalReady,'false');
 assert(row.textContent.includes('곡 변경 후 원본 확인 필요'));
 const reuse=[...row.querySelectorAll('button')].find(b=>b.textContent==='이 곡에 기존 원본 사용');
 assert(!reuse.disabled);reuse.click();await wait(570);
 assert(!db.get(k).data.pendingAttachments?.[l]);
 assert.equal(attachments.get(k)[0].digest,digest);
});
await check('늦게 도착한 빈 목록이 방금 첨부한 원본을 지우지 않음',async()=>{
 w.close();db.clear();attachments.clear();
 let release;
 attachmentGate=new Promise(done=>release=done);
 try{
  await boot();await open(0);type(l,'새로운 곡명');
  const picker=field(l).querySelector('input[type=file]');
  Object.defineProperty(picker,'files',{value:[new w.File(['sample'],'current.pptx')]});
  await picker.onchange();
 }finally{release();attachmentGate=null;}
 await wait(70);
 type(l,'다시 수정한 곡명');
 assert.equal(rec().pendingAttachments[l],attachments.get(app.key())[0].digest);
 assert(field(l).textContent.includes('곡명이 바뀌었습니다'));
 await wait(570);
});
// Corrected notices and quick navigation while a file/save is still pending.
const reviewNotice=raw=>{
 one('#open-notice').click();
 const area=one('#notice-text');area.value=raw;area.dispatchEvent(new w.Event('input'));
 one('#parse-notice').click();return one('#parse-review .primary');
};
const closeNotice=()=>one('[data-close="notice-dialog"]').click();
const lateTextFile=()=>{
 const picker=one('#file-input');let finish;
 const waiting=new Promise(done=>finish=done);
 Object.defineProperty(picker,'files',{configurable:true,value:[{name:'old.txt',text:()=>waiting}]});
 const loaded=picker.onchange({target:picker});
 return async raw=>{finish(raw);await loaded;};
};
await check('저장 대기 중 목록으로 돌아가면 저장 완료 후 경고 해제',async()=>{
 await open(0);type('설교 제목','자동 저장 시험');one('#back-to-dashboard').click();
 await wait(680);
 assert.equal(one('#dash-cards .dash-state').textContent,'입력 중');
});
await check('취소한 수요 파일이 뒤늦게 도착해도 주일 안내문 유지',async()=>{
 await open(0);one('#open-notice').click();const finish=lateTextFile();closeNotice();
 await open(2);one('#open-notice').click();
 await finish('제목: 이전 수요 안내');assert.equal(one('#notice-text').value,'');closeNotice();
});
await check('첨부 후 직접 붙여넣은 안내문 유지',async()=>{
 one('#open-notice').click();const finish=lateTextFile(),area=one('#notice-text');
 area.value='제목: 최신';area.dispatchEvent(new w.Event('input'));
 await finish('제목: 예전');assert.equal(area.value,'제목: 최신');closeNotice();
});
await check('주일 연도와 날짜 대조, 주보 호수 및 광고 날짜 제외',async()=>{
 const [year,month,day]=app.key().split(':')[1].split('-');
 assert(reviewNotice('주일예배 ('+(Number(year)-1)+'-'+month+'-'+day+')\n제목: 과거').disabled);closeNotice();
 assert(!reviewNotice('주일예배 ('+[year,month,day].join('/')+')\n제목: 오늘').disabled);closeNotice();
 assert(!reviewNotice('주보 13-39\n교회 소식: 1/2 모임').disabled);closeNotice();
});
await check('Zoom 비대면 안내 허용 및 대면 안내 차단',async()=>{
 await open(1);
 assert(!reviewNotice('금요기도회 Zoom 비대면\n제목: 화상').disabled);closeNotice();
 assert(reviewNotice('금요기도회 예배당 대면\n제목: 현장').disabled);closeNotice();
});
await check('추가 말씀 수동 수정 보호 및 명시적으로 교체한 후 남은 항목 제거',async()=>{
 await open(0);
 reviewNotice('읽을 말씀: 요 3:16, 요 3:17').click();await wait(70);
 const input=field('추가 말씀 2').querySelector('textarea');
 input.value='요 3:18';input.dispatchEvent(new w.Event('input',{bubbles:true}));
 const correction='읽을 말씀: 요 3:19';
 reviewNotice(correction).click();await wait(70);
 assert.equal(field('추가 말씀 2').querySelector('textarea').value,'요 3:18');
 const apply=reviewNotice(correction);
 one('#parse-review input[data-label="추가 말씀"]').click();apply.click();await wait(570);
 const saved=db.get(app.key()).data;
 assert.equal(saved.fields['추가 말씀 1'].value,'요 3:19');
 for(const group of ['fields','manualOverrides','sourceValues','suspendedFields']){
  assert.equal(saved[group]?.['추가 말씀 2'],undefined);
 }
});
// Usability checks work through the same visible controls as normal entry.
w.close();db.clear();attachments.clear();await boot();await open(0);
await check('첫 사용자가 필수 항목을 누르면 접힌 말씀 영역까지 열고 이동',()=>{
 assert.equal(one('#required-count').textContent,'0 / 2');
 const group=field('설교 제목').closest('.format-group');
 group.querySelector('.group-fold button').click();
 one('#required-list [data-required="설교 제목"]').click();
 assert(!group.classList.contains('is-folded'));assert.equal(focusedLabel(),'설교 제목');
 type('설교 제목','가상 제목');assert.equal(one('#required-count').textContent,'1 / 2');
 assert(one('#required-list [data-required="설교 제목"]').classList.contains('is-ready'));
});
await check('PPT에서 한글 조합을 마친 뒤 Enter로 다음 미입력 칸 이동',()=>{
 field('시작 찬양 2').querySelector('input[type=checkbox]').click();
 type(l,'가상곡');keydown('Enter',true);assert.equal(focusedLabel(),l);
 keydown('Enter');assert.equal(focusedLabel(),'시작 찬양 3');
 const jump=one('#field-jump');jump.value='추가 말씀 1';jump.dispatchEvent(new w.Event('change'));
 assert.equal(focusedLabel(),'추가 말씀 1');keydown('Enter');assert.equal(focusedLabel(),'추가 말씀 1');
 d.activeElement.dispatchEvent(new w.KeyboardEvent('keydown',{key:'Enter',ctrlKey:true,bubbles:true,cancelable:true}));
 assert.equal(focusedLabel(),'결단 찬송');
});
await check('내용이 있는 추가 말씀 삭제 취소 시 원문 유지',()=>{
 const box=field('추가 말씀 1').querySelector('textarea');
 box.value='요 3:16';box.dispatchEvent(new w.Event('input',{bubbles:true}));
 let asked=0;const original=w.confirm;w.confirm=()=>{asked++;return false};
 try{one('[aria-label="추가 말씀 1 삭제"]').click()}finally{w.confirm=original}
 assert.equal(asked,1);assert.equal(rec().fields['추가 말씀 1'].value,'요 3:16');
});
await check('주보 혼합 찬양 목록과 미확정 담당자',async()=>{
 await open(3);
 for(const role of ['주일 인도자','설교자','수요예배 말씀 담당자']){
  assert.equal(inp(role).value,'');
  assert.equal(field(role).querySelector('.field-state').textContent,'미제공');
 }
 reviewNotice('찬양 : 337, 430장, 주님 말씀하시면\\n<목장 말씀 나누기>');
 const rows=all('#parse-review input[data-label]');
 for(const [label,value] of [['별도 찬송','337장'],['봉헌 찬송','430장'],['결단 찬송','주님 말씀하시면']]){
  const cb=rows.find(el=>el.dataset.label===label);
  assert(cb.closest('label').textContent.includes(value));
 }
 closeNotice();
});
await check('주일 결과에서 두 파일 대조, 오류 재시도, 이전 응답 무시',async()=>{
 await open(3);
 const prev=structuredClone(rec().outputs),real=w.fetch;
 Object.assign(rec().outputs.pdf,{fileId:'b'.repeat(32),layoutVersion:'__BULLETIN_VERSION__',changed:false,generated:true});
 Object.assign(rec().outputs.ppt,{fileId:'a'.repeat(32),engineVersion:'__ENGINE_VERSION__',typographyVersion:'__SUNDAY_VERSION__',changed:false,generated:true});
 const panel=one('#sunday-crosscheck'),result=()=>one('[data-tab=result]').click();
 let next=()=>json({error:'파일 확인'},409);
 w.fetch=(url,...rest)=>String(url).startsWith('/api/sunday-crosscheck?')?next():real(url,...rest);
 try{
  result();await wait(20);
  assert(panel.textContent.includes('파일 확인'));
  next=()=>json({status:'mismatch',errors:['설교 제목 입력값'],pending:['특송 미제공']});
  panel.querySelector('button').click();await wait(20);
  assert(panel.textContent.includes('설교 제목 입력값'));assert(panel.textContent.includes('특송 미제공'));
  let finish;
  next=()=>new Promise(resolve=>finish=resolve);
  result();rec().outputs.pdf.changed=true;result();
  finish(json({status:'matched',errors:[],pending:[]}));await wait(30);
  assert(panel.textContent.includes('다시 제작'));
 }finally{
  w.fetch=real;rec().outputs=prev;one('[data-tab=content]').click();
 }
});
await check('주일 PPT와 주보를 목록 없이 왕복하고 잘못 쓴 호수 안내',async()=>{
 await open(2);const k=app.key();type('설교 제목','공통 제목');type('성경 본문','요 3:16');
 one('#paired-work').click();assert.equal(app.key(),k);assert.equal(inp('설교 제목').value,'공통 제목');
 const issue='확정 주보 호수';type(issue,'번호미정');assert(!one('#issue-guidance').hidden);
 assert.equal(inp(issue).getAttribute('aria-invalid'),'true');assert.equal(one('#required-count').textContent,'2 / 3');
 type(issue,'13-39');assert(one('#issue-guidance').hidden);assert.equal(one('#required-count').textContent,'3 / 3');
 one('#paired-work').click();assert.equal(app.key(),k);assert(!field(issue));assert.equal(inp('설교 제목').value,'공통 제목');
 await wait(570);assert.equal(db.get(k).data.fields[issue].value,'13-39');
});
await check('자동 저장 실패 후 입력을 다시 건드리지 않고 직접 저장',async()=>{
 await open(0);const k=app.key();fail=true;type('설교 제목','다시 저장할 입력');await wait(570);
 const action=one('#sync-action');assert(!action.hidden);assert.equal(action.textContent,'다시 저장');
 fail=false;action.click();await wait(80);assert(action.hidden);assert.equal(db.get(k).data.fields['설교 제목'].value,'다시 저장할 입력');
});
await check('동시 수정 시 내 입력과 서버값 비교 후 취소',async()=>{
 const k=app.key();db.get(k).revision++;db.get(k).data.fields['설교 제목'].value='서버 저장본';
 type('설교 제목','내 수정본');await wait(580);
 one('[data-tab=result]').click();one('#sync-action').click();assert.equal(app.tab,'content');
 // Switching back starts a fresh lookup. Keep this page alive until it completes.
 for(let i=0;i<40&&!app.syncState(k).attachmentsReady;i++)await wait(15);
 assert(app.syncState(k).attachmentsReady);
 const detail=one('#sync-banner details');assert(detail.open);
 assert(detail.textContent.includes('내 수정본'));assert(detail.textContent.includes('서버 저장본'));
 const original=w.confirm;w.confirm=()=>false;
 try{all('#sync-banner button').find(b=>b.textContent==='서버 내용 확인').click()}finally{w.confirm=original}
 assert.equal(inp('설교 제목').value,'내 수정본');assert.equal(db.get(k).data.fields['설교 제목'].value,'서버 저장본');
});
console.log(JSON.stringify({results,errors,requests:calls.length},null,1));w.close();process.exitCode=Number(errors.length>0||results.some(r=>r[1]!=='pass'));
})().catch(e=>{console.error(e);w?.close();process.exitCode=1})
