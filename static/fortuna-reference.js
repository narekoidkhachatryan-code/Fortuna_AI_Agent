(function(){
const $=id=>document.getElementById(id),KEY='fortuna_workspace_preferences';
const defaults={company:'FORTUNA',timezone:'Asia/Almaty',language:'ru',currency:'KZT',tone:'Дружелюбный',length:'Средняя',scope:'По всей базе знаний',suggestions:true,orderNotify:true,messageNotify:true,dailySummary:false,paymentCurrency:'KZT',theme:document.documentElement.dataset.theme||'light',accent:'graphite'};
const fields={company:'pref-company',timezone:'pref-timezone',language:'pref-language',currency:'pref-currency',tone:'pref-tone',length:'pref-length',scope:'pref-scope',suggestions:'pref-suggestions',orderNotify:'pref-order-notify',messageNotify:'pref-message-notify',dailySummary:'pref-daily-summary',paymentCurrency:'pref-payment-currency',theme:'pref-theme',accent:'pref-accent'};
function read(){try{return {...defaults,...JSON.parse(localStorage.getItem(KEY)||'{}')}}catch(e){return {...defaults}}}
function apply(){const p=read();Object.entries(fields).forEach(([k,id])=>{const el=$(id);if(!el)return;if(el.type==='checkbox')el.checked=!!p[k];else el.value=p[k]??defaults[k]});}
function save(){const p={};Object.entries(fields).forEach(([k,id])=>{const el=$(id);if(el)p[k]=el.type==='checkbox'?el.checked:el.value});localStorage.setItem(KEY,JSON.stringify(p));if(p.theme){document.documentElement.dataset.theme=p.theme;localStorage.setItem('fortuna_theme',p.theme);const t=$('theme-toggle');if(t)t.textContent=p.theme==='light'?'☾ Тёмная':'☀ Светлая'}const b=$('save-preferences');if(b){b.textContent='✓ Сохранено';setTimeout(()=>b.textContent='✓ Сохранить изменения',1500)}}
function init(){apply();$('save-preferences')?.addEventListener('click',save);$('pref-logout')?.addEventListener('click',()=>$('logout')?.click());document.querySelectorAll('[data-view="preferences"]').forEach(x=>x.addEventListener('click',apply));}
window.FortunaPreferences={apply,save};
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);else init();
})();
