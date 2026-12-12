import fs from 'node:fs/promises';
import {Workbook, SpreadsheetFile} from '@oai/artifact-tool';
const d=JSON.parse(await fs.readFile('matrix.json','utf8'));
const w=Workbook.create();
const ink='#152C43', navy='#203B61', mild='#F2F6FB', gray='#415975', line='#BDCEDF', link='#194E92';
const names=['Support','Integration','Tests','Versions'];
const [s,r,t,v]=names.map(n=>w.worksheets.add(n));
const lettr=n=>String.fromCharCode(65+n);
const font={name:'Arial',size:10,color:ink};
function fmt(c,f){c.format=f;}
function text(c,x){c.values=[[x]];}
function rowH(sh,i,h){sh.getRange('A'+i).format.rowHeightPx=h;}
function content(sh,range){return sh.getRange(range);}
function title(sh,ws,label,rows,subtitle,context,limit){
   sh.showGridLines=false;
   const last=lettr(ws.length-1);
   const full=sh.getRange('A1:'+last+rows);
   fmt(full,{font,verticalAlignment:'center',horizontalAlignment:'left',fill:'#FFFFFF'});
   for(let j=0;j<ws.length;j++)sh.getCell(0,j).format.columnWidthPx=ws[j];
   sh.getRange('A1:'+last+'1').format.rowHeightPx=9;
   const top=sh.getRange('A2:'+last+'2');
   fmt(top,{font:{...font,size:16,bold:true,color:ink},borders:{bottom:{color:navy,style:'medium'}},wrapText:false,verticalAlignment:'center'});
   text(sh.getRange('A2'),label);rowH(sh,2,35);
   for(const [i,msg] of [[3,subtitle],[4,context],[5,limit]]){
      const x=sh.getRange('A'+i+':'+last+i);
      x.format.wrapText=false;x.format.font={...font,bold:i===3,color:i===3?navy:gray};text(sh.getCell(i-1,0),msg);rowH(sh,i,i===3?27:23);
   }
   sh.freezePanes.freezeRows(6);
   sh.freezePanes.freezeColumns(1);
}
function tbl(sh,at,headers,rows,tableName,height,titleWidth=1){
 const n=headers.length,last=lettr(n-1),to=at+rows.length;
 const block=sh.getRange('A'+at+':'+last+to);
 block.values=[headers,...rows];if (tableName!=='InventoryTable'){const tb=sh.tables.add('A'+at+':'+last+to,true,tableName);
 tb.style='TableStyleLight1';tb.showFilterButton=true;tb.showBandedRows=false;}
 block.format.wrapText=true;block.format.verticalAlignment='center';block.format.horizontalAlignment='left';
 const header=sh.getRange('A'+at+':'+last+at);
 fmt(header,{fill:navy,font:{...font,color:'#FFFFFF',bold:true},horizontalAlignment:'center',verticalAlignment:'center',wrapText:true,borders:{insideVertical:{style:'thin',color:'#FFFFFF'}}});
 rowH(sh,at,33);
 rows.forEach((v,k)=>{
   const i=at+1+k;const b=sh.getRange('A'+i+':'+last+i);
   b.format.fill=k%2?mild:'#FFFFFF';
   b.format.font=font;
   sh.getRange('A'+i+':'+lettr(titleWidth-1)+i).format.font={...font,bold:true,color:navy};
   rowH(sh,i,typeof height==='number'?height:height[k]);
 });
}
function applyLabel(sh,range,vals){
 for(const [label,fill,color] of vals)sh.getRange(range).conditionalFormats.add('cellIs',{operator:'equal',formula:'"'+label+'"',format:{fill,font:{bold:true,color}}});
}
s.tabColor=navy;
title(s,[177,113,126,126,135,140,436],'CurrierForge harness support',32,
'12 Dec 2026     Pilot OpenBot on Windows or WSL and Pi on Windows. Keep Codex read-only in the tested sandboxes.',
'Exchange means the command path passed all 20 checks. No standard idle wake into the new inbox has passed an end-to-end test.',
'WSL 2 runs Linux inside Windows. Native Linux is a separate target. Filter by decision or by operating system. The key is below the table.');
tbl(s,6,['Harness','Decision','Windows','WSL 2','Native Linux','Wake scope','Reason and next step'],d.summary,'SupportTable',52);
applyLabel(s,'B7:B23',[['Pilot','#DBEFE8','#115443'],['Observer','#E0EBFA','#224C80'],['Test next','#E7EDFE','#243D85'],['Recheck','#FFF1D6','#85500B'],['Hold','#FCE6DB','#852812']]);
applyLabel(s,'C7:E23',[['Exchange','#DFF1EB','#185746'],['Read only','#E4EFFD','#224C80'],['Failed','#FCE3D9','#8A351C'],['Earlier pilot','#FFF1D6','#85500B'],['Win bridge','#FFF1D6','#85500B']]);
const defs=[
['Exchange','The active harness exchanged test messages through the current inbox build. This covers commands, independent of automatic notification.'],
['Read only','Reading succeeded. The tested sandbox refused the acknowledgement and left the task open.'],
['Earlier pilot','The hosted team completed a private exchange on the older build using a one-time wake.'],
['CLI seen / Extension','A command-line tool responded locally or an extension was present. A CurrierForge exchange is untested.'],
['Launcher / Win bridge','A launcher alone cannot prove the underlying program works. A Win bridge selects a Windows executable from WSL.'],
['Docs only / Unverified','Docs only means the vendor describes that platform. Unverified means the route is unresolved. N/A means this hosted environment has no such local target.'],
['Wake scope','Possible ways to reach an idle session. Client only means a process the client controls. Server, peer or child routes apply only within their documented boundaries.']
];
function heading(sh,n,last,title){const a=sh.getRange('A'+n+':'+last+n);fmt(a,{fill:'#DFE8F4',font:{...font,bold:true,color:navy},verticalAlignment:'center',wrapText:false});text(sh.getCell(n-1,0),title);rowH(sh,n,28);}
function notes(sh,n,arr){arr.forEach(([a,b],k)=>{text(sh.getCell(n-1+k,0),a);text(sh.getCell(n-1+k,1),b);sh.getCell(n-1+k,0).format.font={...font,bold:true,color:navy};rowH(sh,n+k,26);});}
rowH(s,24,12);heading(s,25,'G','How to read the matrix');notes(s,26,defs);
title(r,[177,367,377,371],'Integration constraints',23,
'The command path and the wake path need independent tests. Use only a content-free wake through a permitted route.',
'The active bot reads the task from its own inbox. The sender needs a receipt from that bot before treating it as acknowledged.',
'RPC is a structured command channel. A client-owned session is one the calling application controls. The Versions tab links to the product documentation.');
tbl(r,6,['Harness','Rules and command access','How an idle turn could start','First condition to verify'],d.details,'IntegrationTable',85);
title(t,[188,160,134,370,365,267],'What the tests established',26,
'12 Dec 2026     Synthetic messages in separate temporary stores. The native Debian example is an earlier result relayed by the owner.',
'Inbox tree 69d98e6b is a local draft over commit 10f395a9. The Python file matched the tested copy before the command probes.',
'References identify individual tests in this historical snapshot. No live routing changed during the tests.');
tbl(t,6,['Path','Environment','Result','Observed behavior','Limit on support','Reference'],d.tries,'ProbeTable',85);
applyLabel(t,'C7:C14',[['ACK refused','#FFF1D6','#85500B'],['Launch failed','#FCE3D9','#8A351C'],['Earlier pilot','#FFF1D6','#85500B']]);
rowH(t,15,12);heading(t,16,'F','Checks and limits');
d.gates.forEach(([a,b,c],j)=>{
 const i=17+j;
 const band=t.getRange('A'+i+':F'+i);band.format.fill=j%2?mild:'#FFFFFF';
 text(t.getCell(i-1,0),a);text(t.getCell(i-1,1),b);
 t.getCell(i-1,0).format.font={...font,color:navy,bold:true};
 t.getCell(i-1,1).format.font={...font,color:gray};
 t.getRange('A'+i+':B'+i).format.wrapText=true;
 const group=t.getRange('C'+i+':E'+i); group.merge();text(t.getCell(i-1,2),c);group.format.wrapText=true;group.format.verticalAlignment='center';
 rowH(t,i,56);
});
rowH(t,25,11);text(t.getRange('A26'),'Verified application SHA-256     ef39aae99ca033798b8b2263b7a96ab636c64bcfaa96d867f9e2f1f310c42493');t.getRange('A26').format.font={...font,color:gray};rowH(t,26,25);
title(v,[172,181,208,348,18,137,137,147,145],'Local versions and sources',23,
'12 Dec 2026     The local inventory is specific to this computer. The links open publisher documentation or project discussions.',
'Not found means the command was absent from the checked shell path. A version number confirms only that a launcher answered.',
'The two internal routes use the Tests tab. Native Linux has a separate evidence requirement. WSL results never count as a native Debian run.');
tbl(v,6,['Harness','Windows version','WSL version','What was verified'],d.versions.map(row=>row.slice(0,4)),'InventoryTable',69);
const hh=v.getRange('F6:I6');hh.values=[['Source 1','Source 2','Source 3','Source 4']];fmt(hh,{fill:navy,font:{...font,bold:true,color:'#FFFFFF'},horizontalAlignment:'center',verticalAlignment:'center',borders:{insideVertical:{style:'thin',color:'#FFFFFF'}}});
v.getRange('F7:I23').values=d.versions.map(row=>row.slice(5));
for(let i=7;i<=23;i++){const cells=v.getRange('F'+i+':I'+i);cells.format.wrapText=true;cells.format.fill=i%2?'#FFFFFF':mild;cells.format.font={...font,color:link,underline:'single'};}
v.getRange('F7').format.font={...font,bold:true,color:gray};v.getRange('F10').format.font={...font,bold:true,color:gray};
w.recalculate();
for(const [sh,rng] of [[s,'A6:G10'],[r,'A6:D9'],[t,'A6:F12'],[v,'A6:I11']]) {
 const a=await w.inspect({kind:'table',range:sh.name+'!'+rng,include:'values,formulas',tableMaxRows:7,tableMaxCols:9,maxChars:4000});
 if (!a.ndjson.includes('OpenBot'))throw Error('Missing header rows in '+sh.name);
 console.log('verified',sh.name,sh.tables.items.length);
}
const issues=await w.inspect({kind:'match',searchTerm:'#REF!|#DIV/0!|#VALUE!|#NAME\\?|#N/A|#NUM!|#NULL!|#SPILL!|#CALC!',options:{useRegex:true,maxResults:10},summary:'formula check'});console.log('scan',issues.ndjson.slice(0,200));
const previews=[['Support','A1:G23'],['Support','A24:G32'],['Integration','A1:D23'],['Tests','A1:F26'],['Versions','A1:I23']];
for(const [idx,[name,range]] of previews.entries()){
 if(idx<3)continue;
 const bytes=await w.render({sheetName:name,range,scale:1,format:'png'}); await fs.writeFile('view'+idx+'.png',new Uint8Array(await bytes.arrayBuffer()));
}
const out=await SpreadsheetFile.exportXlsx(w);await out.save('matrix-stage.bin');
console.log('staged',d.summary.length,'harnesses',d.links.length,'publisher links');
