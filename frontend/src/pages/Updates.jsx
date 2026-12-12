import { useEffect, useState } from "react";
import { Sparkles, ArrowRight, Megaphone, Trash2, Send } from "lucide-react";
import { api, fmtDate } from "../lib";
import { Title, Loader, Sheet, useToast } from "../ui";
import { go } from "../App";

const ROLE_OPT = [["planner", "Team Leader / Planner"], ["channel_pic", "PIC Channel"], ["finance", "Finance / Revenue"], ["data", "Data & Tech"], ["viewer", "Viewer"]];
const PAGES = [["", "Tanpa link"], ["/hujan", "Musim hujan"], ["/rekomendasi", "Rekomendasi"], ["/kalender", "Kalender"], ["/rencana", "Rencana 3 bulan"],
  ["/library", "Library"], ["/performa", "Performa promo"], ["/belajar", "Data belajar"], ["/produk", "Produk & HPP"], ["/harga", "Harga jual sehat"], ["/platform", "Platform & Biaya"]];

function Item({ u, onGo, onDelete, fresh }) {
  return (
    <article className="flex gap-3">
      <span className={`shrink-0 mt-0.5 w-9 h-9 rounded-full flex items-center justify-center ${u.custom ? "bg-[#F6E7C8] text-[#8A5A12]" : "bg-blush text-bata"}`}>
        {u.custom ? <Megaphone size={17} /> : <Sparkles size={17} />}</span>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-baseline gap-x-2">
          <h4 className="font-extrabold text-[15.5px] leading-snug">{u.title}</h4>
          {fresh && <span className="rounded-full bg-bata text-cream px-2 py-px text-[11px] font-bold">Baru</span>}
        </div>
        <div className="text-[12px] text-ink/50">{fmtDate(u.date)}{u.custom ? ` · pengumuman ${u.by || ""}` : ""}</div>
        <p className="text-[14px] text-ink/75 mt-1">{u.text}</p>
        <div className="flex flex-wrap gap-2 mt-1.5">
          {u.to && <button className="inline-flex items-center gap-1 text-[13.5px] font-bold text-bata min-h-[36px]" onClick={() => onGo(u.to)}>Buka<ArrowRight size={15} /></button>}
          {onDelete && u.custom && <button className="inline-flex items-center gap-1 text-[13px] font-semibold text-ink/55 min-h-[36px]" onClick={() => onDelete(u)}><Trash2 size={14} />Hapus</button>}
        </div>
      </div>
    </article>
  );
}

/** Pop-up setelah login: hanya pembaruan yang belum dilihat orang ini. */
export function WhatsNew({ st, reload }) {
  const n = st?.updates?.count || 0;
  const key = `crk_wn_${st?.user?.id}`;
  const [open, setOpen] = useState(() => { try { return n > 0 && !sessionStorage.getItem(key); } catch { return n > 0; } });
  useEffect(() => { if (n > 0) { try { if (!sessionStorage.getItem(key)) setOpen(true); } catch { setOpen(true); } } }, [n]); // eslint-disable-line
  const later = () => { try { sessionStorage.setItem(key, "1"); } catch { /* */ } setOpen(false); };
  const done = async (to) => {
    try { await api("/updates/seen", { method: "POST" }); } catch { /* */ }
    try { sessionStorage.setItem(key, "1"); } catch { /* */ }
    setOpen(false); reload();
    if (to) go(to);
  };
  if (!n) return null;
  return (
    <Sheet open={open} onClose={later} title={n === 1 ? "Ada 1 pembaruan" : `Ada ${n} pembaruan`}>
      <div className="space-y-4">
        {st.updates.unseen.map((u) => <Item key={u.id} u={u} onGo={(to) => done(to)} />)}
        <div className="flex flex-wrap gap-2 pt-1">
          <button className="btn-primary" onClick={() => done()}>Sudah dibaca</button>
          <button className="btn-ghost" onClick={later}>Ingatkan saat login berikutnya</button>
        </div>
      </div>
    </Sheet>
  );
}

export default function Updates({ st, reload }) {
  const toast = useToast();
  const [d, setD] = useState(null);
  const [form, setForm] = useState(null);
  const [busy, setBusy] = useState(false);
  const load = () => api("/updates").then(setD).catch((e) => toast(e.message, "bad"));
  useEffect(() => { load(); }, []); // eslint-disable-line
  const fresh = new Set((st.updates?.unseen || []).map((u) => u.id));
  useEffect(() => { if (st.updates?.count) api("/updates/seen", { method: "POST" }).then(() => reload()).catch(() => {}); }, []); // eslint-disable-line

  const post = async () => {
    setBusy(true);
    try {
      await api("/updates", { method: "POST", body: { ...form, to: form.to || null } });
      toast("Pengumuman terkirim. Tampil saat tim login berikutnya."); setForm(null); load();
    } catch (e) { toast(e.message, "bad"); } finally { setBusy(false); }
  };
  const del = async (u) => {
    try { await api(`/updates/${u.id}`, { method: "DELETE" }); toast("Pengumuman dihapus"); load(); } catch (e) { toast(e.message, "bad"); }
  };
  if (!d) return <Loader text="Membuka pembaruan…" />;
  return (
    <div className="space-y-4 max-w-3xl">
      <Title a="Yang" b="baru" sub="Fitur baru di dashboard. Yang belum Anda lihat muncul sekali setelah login."
        right={d.canPost && <button className="btn-soft" onClick={() => setForm({ title: "", text: "", to: "", only: [] })}><Megaphone size={16} />Buat pengumuman</button>} />
      <section className="card p-4 space-y-5">
        {d.items.map((u) => <Item key={u.id} u={u} fresh={fresh.has(u.id)} onGo={go} onDelete={d.canPost ? del : null} />)}
      </section>
      <Sheet open={!!form} onClose={() => setForm(null)} title="Pengumuman untuk tim">
        {form && (
          <div className="space-y-3">
            <label className="block"><span className="lbl">Judul</span>
              <input className="field" maxLength={80} value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} /></label>
            <label className="block"><span className="lbl">Isi</span>
              <textarea className="field min-h-[110px]" maxLength={600} value={form.text} onChange={(e) => setForm({ ...form, text: e.target.value })} />
              <span className="text-[12px] text-ink/50">{form.text.length}/600</span></label>
            <label className="block"><span className="lbl">Tombol Buka mengarah ke</span>
              <select className="field" value={form.to} onChange={(e) => setForm({ ...form, to: e.target.value })}>
                {PAGES.map(([k, l]) => <option key={k} value={k}>{l}</option>)}</select></label>
            <div><span className="lbl">Untuk siapa <span className="font-normal text-ink/50">(kosong = semua orang)</span></span>
              <div className="flex flex-wrap gap-1.5">{ROLE_OPT.map(([k, l]) => {
                const on = form.only.includes(k);
                return <button key={k} type="button" aria-pressed={on} onClick={() => setForm({ ...form, only: on ? form.only.filter((x) => x !== k) : [...form.only, k] })}
                  className={`rounded-full px-3 min-h-[36px] text-[13px] font-semibold border ${on ? "bg-bata text-cream border-bata" : "border-line bg-white/60 text-ink/75"}`}>{l}</button>;
              })}</div></div>
            <button className="btn-primary" disabled={busy || !form.title.trim() || !form.text.trim()} onClick={post}><Send size={16} />{busy ? "Mengirim…" : "Kirim pengumuman"}</button>
          </div>
        )}
      </Sheet>
    </div>
  );
}
