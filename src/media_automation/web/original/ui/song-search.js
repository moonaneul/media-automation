(function(root){
'use strict';
const normalize=s=>s.normalize('NFKC').toLowerCase().replace(/[\s\p{P}\p{S}]/gu,'');
const digits=s=>s.match(/\d+/g)?.join('|')||'';

// Each catalog refresh replaces the song objects. Reuse normalized titles across keystrokes.
const titleCache=new WeakMap();
function titleKeys(song){
 let keys=titleCache.get(song);
 if(!keys){
  keys=[song.title,...(song.aliases||[])].map(name=>{
   const title=normalize(name);
   // NFKC converts typed consonants (ㅇㅎ) to the same leading jamo as NFD.
   const letters=title.normalize('NFD');
   const initials=letters.replace(/[\u1161-\u1175\u11A8-\u11C2]/g,'');
   return {title,letters,initials,numbers:digits(title)};
  });
  titleCache.set(song,keys);
 }
 return keys;
}

// Adjacent transpositions count as one typo. Stop once a match is out of reach.
function distance(a,b,limit){
 if(Math.abs(a.length-b.length)>limit)return Infinity;
 let previous, row=Array.from({length:b.length+1},(_,j)=>j);
 for(let i=1;i<=a.length;i++){
  const next=[i];
  let best=i;
  for(let j=1;j<=b.length;j++){
   let cost=Math.min(next[j-1]+1,row[j]+1,row[j-1]+(a[i-1]!==b[j-1]));
   if(i>1&&j>1&&a[i-1]===b[j-2]&&a[i-2]===b[j-1])cost=Math.min(cost,previous[j-2]+1);
   next.push(cost);
   best=Math.min(best,cost);
  }
  if(best>limit)return Infinity;
  previous=row;
  row=next;
 }
 return row[b.length]<=limit?row[b.length]:Infinity;
}

function similarityCost(query,letters,numbers,{title,letters:other,numbers:otherNumbers}){
 const length=Math.max(query.length,title.length);
 if(title.length<2||Math.abs(query.length-title.length)>3||numbers!==otherNumbers)return Infinity;
 // In two-syllable titles require a single letter change, not an arbitrary syllable.
 if(length===2&&query[0]===title[1]&&query[1]===title[0])return .5;
 const syllables=distance(query,title,Math.min(3,Math.floor(length*.35)));
 if(!letters)return syllables/length;
 const size=Math.max(letters.length,other.length);
 const changes=distance(letters,other,length<=3?1:2);
 return Math.min(syllables/length,changes/size);
}

function prefixMatches(q,catalog,byInitials=false){
 const matches=[];
 for(const song of catalog){
  const keys=titleKeys(song);
  if(!byInitials&&keys.some(key=>key.title===q))continue;
  const index=byInitials
   ?keys.findIndex(key=>key.initials.startsWith(q))
   :keys.findIndex(key=>key.title.startsWith(q)&&!(/\d$/.test(q)&&/\d/.test(key.title[q.length])));
  if(index<0)continue;
  const full=byInitials&&keys[index].initials===q;
  matches.push({song,full,alias:index>0,length:keys[0].title.length});
 }
 matches.sort((a,b)=>b.full-a.full||a.alias-b.alias||a.length-b.length||a.song.title.localeCompare(b.song.title,'ko'));
 return matches.slice(0,3).map(entry=>entry.song);
}

function search(value,catalog=[],edition,includeLonger=false){
 const query=value.normalize('NFKC').trim();
 const q=normalize(query);
 if(!q)return {status:'empty',candidates:[]};
 // Initials are always suggestions, even if a single song or an alias matches.
 if(/^[\u1100-\u1112]+$/.test(q)){
  const candidates=q.length>=2?prefixMatches(q,catalog,true):[];
  return {status:candidates.length?'suggest':'missing',match:'initials',candidates};
 }
 const number=query.match(/^(?:(새찬송가|구찬송가|찬송가)\s*)?(\d+)\s*장?$/);
 let exact=[];
 if(number){
  const selected=number[1]==='새찬송가'?'new':number[1]==='구찬송가'?'old':edition;
  if(!selected)return {status:'edition',number:Number(number[2]),candidates:[]};
  exact=catalog.filter(s=>s.edition===selected&&s.number===Number(number[2]));
 }else{
  exact=catalog.filter(song=>titleKeys(song).some(key=>key.title===q));
  if(q.length>=2&&q.length<=203&&!/^\d+장?$/.test(q)){
   const prefixes=!exact.length||includeLonger?prefixMatches(q,catalog):[];
   if(exact.length){
    const result={status:exact.length===1?'exact':'choose',candidates:exact};
    if(prefixes.length)result.completions=prefixes;
    return result;
   }
   if(prefixes.length)return {status:'suggest',match:'prefix',candidates:prefixes};
   const letters=/[가-힣]/.test(q)?q.normalize('NFD'):null;
   const numbers=digits(q);
   const nearby=[];
   for(const song of catalog){
    let score=Infinity;
    for(const key of titleKeys(song))score=Math.min(score,similarityCost(q,letters,numbers,key));
    if(Number.isFinite(score))nearby.push({song,score});
   }
   const candidates=nearby.sort((a,b)=>a.score-b.score).slice(0,3).map(entry=>entry.song);
   if(candidates.length)return {status:'suggest',candidates};
  }
 }
 return {status:exact.length===1?'exact':exact.length?'choose':'missing',candidates:exact};
}
const api={search,normalize};
if(typeof module!=='undefined')module.exports=api;else root.SongSearch=api;
})(typeof window==='undefined'?{}:window);
