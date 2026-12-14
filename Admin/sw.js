const C='tazk-admin-v2';
self.addEventListener('install',e=>{e.waitUntil(caches.open(C).then(c=>c.addAll(['./','./index.html'])).catch(()=>{}).then(()=>self.skipWaiting()))});
self.addEventListener('activate',e=>e.waitUntil(caches.keys().then(ks=>Promise.all(ks.filter(k=>k!==C).map(k=>caches.delete(k)))).then(()=>self.clients.claim())));
self.addEventListener('fetch',e=>{
 if(e.request.mode!=='navigate')return;
 e.respondWith(fetch(e.request).then(r=>{const c=r.clone();caches.open(C).then(x=>x.put('./index.html',c));return r}).catch(()=>caches.match('./index.html')));
});
// Web push. Always show a notification (iPhone revokes push that stays silent) and tell open windows to refresh right away.
self.addEventListener('push',e=>{
 let d={};try{d=e.data?e.data.json():{}}catch(x){}
 const opt={body:d.body||'',tag:d.tag||undefined,renotify:!!d.tag,icon:'icon-192.png',badge:'icon-192.png',vibrate:[200,80,200],data:{url:d.url||'./'}};
 e.waitUntil(Promise.all([
  self.registration.showNotification(d.title||'TAZK',opt),
  self.clients.matchAll({type:'window',includeUncontrolled:true}).then(cs=>cs.forEach(c=>c.postMessage({type:'push',title:d.title,body:d.body,tag:d.tag})))
 ]));
});
self.addEventListener('notificationclick',e=>{
 e.notification.close();
 e.waitUntil(self.clients.matchAll({type:'window',includeUncontrolled:true}).then(cs=>{if(cs.length&&cs[0].focus)return cs[0].focus();return self.clients.openWindow('./')}));
});
