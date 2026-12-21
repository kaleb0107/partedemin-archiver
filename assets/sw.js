// Partedemin Archiver — envio de obras em segundo plano
function abrirDB(){return new Promise(function(res,rej){
  var r=indexedDB.open('partedemin-envios',1);
  r.onupgradeneeded=function(){r.result.createObjectStore('fila',{keyPath:'id'});};
  r.onsuccess=function(){res(r.result);}; r.onerror=function(){rej(r.error);};});}
function lerFila(db){return new Promise(function(res,rej){
  var q=db.transaction('fila').objectStore('fila').getAll();
  q.onsuccess=function(){res(q.result);}; q.onerror=function(){rej(q.error);};});}
function apagar(db,id){return new Promise(function(res){
  var t=db.transaction('fila','readwrite'); t.objectStore('fila').delete(id);
  t.oncomplete=res; t.onerror=res;});}
async function processar(){
  var db=await abrirDB(); var itens=await lerFila(db);
  for(var i=0;i<itens.length;i++){ var item=itens[i];
    var fd=new FormData();
    item.fields.forEach(function(par){fd.append(par[0],par[1]);});
    item.files.forEach(function(f){fd.append(f[0],f[3],f[1]);});
    var resp=await fetch(item.url,{method:'POST',body:fd,redirect:'follow'});
    if(!resp.ok && resp.status!==303) throw new Error('HTTP '+resp.status);
    await apagar(db,item.id);
    var clientes=await self.clients.matchAll({includeUncontrolled:true});
    clientes.forEach(function(c){c.postMessage({tipo:'envio-concluido',
      titulo:item.titulo,url:resp.url});});
  }
}
self.addEventListener('install',function(e){self.skipWaiting();});
self.addEventListener('activate',function(e){e.waitUntil(self.clients.claim());});
self.addEventListener('sync',function(e){
  if(e.tag==='enviar-obras') e.waitUntil(processar());});
self.addEventListener('message',function(e){
  if(e.data&&e.data.tipo==='processar-agora') e.waitUntil(processar().catch(function(){}));});
