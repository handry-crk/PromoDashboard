import { useEffect, useState } from "react";
import { CloudRain, Sun, RefreshCw, MapPin, Plus, Trash2, Save, RotateCcw } from "lucide-react";
import { api } from "../lib";
import { Sheet, useToast } from "../ui";

const DAY = ["Hari ini", "Besok", "Lusa"];
const hh = (h) => `${String(h).padStart(2, "0")}.00`;
const dayName = (ymd) => new Date(ymd + "T12:00:00").toLocaleDateString("id-ID", { weekday: "short", day: "numeric", month: "short" });
const cell = (x) => {
  if (x.mm == null) return "#ECE6DA";
  if (x.mm >= 5) return "#2F4F6B";
  if (x.mm >= 2) return "#557795";
  if (x.mm >= 0.5 || (x.prob ?? 0) >= 70) return "#8FA9C0";
  if ((x.prob ?? 0) >= 40) return "#C9D6E1";
  return "#F3EEE3";
};

let cache = null;
export function useWeather() {
  const [w, setW] = useState(cache);
  const [busy, setBusy] = useState(false);
  const load = async (refresh) => {
    setBusy(true);
    try { cache = await api(`/weather${refresh ? "?refresh=true" : ""}`); setW(cache); } catch { /* panel menampilkan kosong */ } finally { setBusy(false); }
  };
  useEffect(() => { if (!cache) load(); }, []); // eslint-disable-line
  return [w, load, busy];
}

/** Kartu kecil di Beranda: hari ini dan besok per area. */
export function RainHomeCard() {
  const [w] = useWeather();
  if (!w || !w.points?.length) return null;
  const alerts = Object.entries(w.areas).flatMap(([a, v]) => v.days.slice(0, 2).map((d, i) => ({ a, label: v.label, d, i }))).filter((x) => x.d.rainy);
  return (
    <a href="#/hujan" className="card p-4 flex gap-3 items-start hover:border-bata/40">
      <span className={`shrink-0 w-10 h-10 rounded-full flex items-center justify-center ${alerts.length ? "bg-[#DCE5EC] text-[#2F4F6B]" : "bg-[#F6E7C8] text-[#8A5A12]"}`}>
        {alerts.length ? <CloudRain size={20} /> : <Sun size={20} />}</span>
      <div className="min-w-0">
        <div className="font-extrabold">{alerts.length ? "Hujan di jam promo" : "Jam promo diprakirakan kering"}</div>
        {alerts.length ? alerts.map((x) => (
          <div key={x.a + x.i} className="text-[13.5px] text-ink/75">
            <b>{DAY[x.i]}</b> di {x.label}: hujan sekitar {x.d.window} ({x.d.rainyPoints}/{x.d.points} titik). Siapkan Paket Ngeju Jam Hujan.
          </div>
        )) : <div className="text-[13.5px] text-ink/70">Hari ini dan besok, jam buka diprakirakan kering di sebagian besar titik. Dorong traffic gerobak seperti biasa.</div>}
        <div className="text-[11.5px] text-ink/45 mt-1">{w.attribution}</div>
      </div>
    </a>
  );
}

/** Panel prakiraan di halaman Musim hujan. */
export function RainForecast({ area, canEdit }) {
  const toast = useToast();
  const [w, load, busy] = useWeather();
  const [day, setDay] = useState(0);
  const [edit, setEdit] = useState(null);
  const [saving, setSaving] = useState(false);
  if (!w) return <section className="card p-4 text-[14px] text-ink/60">Mengambil prakiraan cuaca…</section>;
  const A = w.areas[area];
  const pts = w.points.filter((p) => p.area === area);

  const save = async (body) => {
    setSaving(true);
    try { await api("/weather/points", { method: "PUT", body }); setEdit(null); cache = null; await load(); toast(body.reset ? "Titik kembali ke bawaan" : "Titik cuaca tersimpan"); }
    catch (e) { toast(e.message, "bad"); } finally { setSaving(false); }
  };

  return (
    <section className="card p-4 space-y-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="font-extrabold text-[17px]">Prakiraan hujan, {A.label}</div>
          <div className="text-[12.5px] text-ink/55">{pts.length} titik acuan · jam hujan musim {A.window} ({A.rainSource === "prakiraan" ? "dari prakiraan" : "asumsi"}) · diperbarui tiap jam
            {w.fetchedAt ? ` · terakhir ${new Date(w.fetchedAt).toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit" })}` : ""}</div>
        </div>
        <div className="flex gap-2">
          {canEdit && <button className="btn-ghost !min-h-[38px] !text-[13px]" onClick={() => setEdit(w.points.map(({ id, area: a, name, lat, lon }) => ({ id, area: a, name, lat, lon })))}><MapPin size={15} />Titik</button>}
          {canEdit && <button className="btn-ghost !min-h-[38px] !text-[13px]" disabled={busy} onClick={() => load(true)} aria-label="Ambil ulang data cuaca"><RefreshCw size={15} className={busy ? "animate-spin" : ""} /></button>}
        </div>
      </div>
      {w.error && <div className="rounded-xl bg-blush px-3 py-2 text-[13px] text-bata">{w.error}</div>}
      {pts.length > 0 && pts[0].days && (
        <>
          <div className="grid grid-cols-3 gap-2">
            {A.days.map((d, i) => (
              <button key={d.date} onClick={() => setDay(i)} aria-pressed={day === i}
                className={`text-left rounded-2xl border p-2.5 ${day === i ? "border-bata ring-1 ring-bata" : "border-line"} ${d.rainy ? "bg-[#DCE5EC]" : "bg-white/55"}`}>
                <div className="text-[12px] font-bold text-ink/60">{DAY[i]} · {dayName(d.date)}</div>
                <div className="flex items-center gap-1.5 mt-0.5 font-extrabold text-[15px]" style={{ color: d.rainy ? "#2F4F6B" : "#8A5A12" }}>
                  {d.rainy ? <CloudRain size={16} /> : <Sun size={16} />}{d.rainy ? "Hujan" : "Kering"}</div>
                <div className="text-[12px] text-ink/65 num">{d.rainy ? d.window : "Jam buka kering"}</div>
                <div className="text-[11.5px] text-ink/50 num">{d.rainyPoints}/{d.points} titik hujan</div>
              </button>
            ))}
          </div>
          <p className="text-[13.5px] text-ink/75">
            {A.days[day].rainy
              ? `Hujan sekitar ${A.days[day].window}. Jalankan menu jam hujan (Paket Ngeju) mulai ${hh(A.days[day].firstRain)}, dan dorong promo Sebelum Hujan sampai jam itu.`
              : `Jam buka diprakirakan kering di sebagian besar titik. Tidak perlu menu jam hujan; jualan gerobak normal.`}
          </p>
          <div className="overflow-x-auto -mx-1 px-1">
            <table className="text-[11.5px] border-separate" style={{ borderSpacing: 2 }}>
              <thead><tr><th className="text-left font-semibold text-ink/50 pr-2 sticky left-0 bg-paper">Titik</th>
                {pts[0].days[day].hours.map((x) => <th key={x.h} className={`font-semibold num w-4 ${x.h % 3 ? "text-transparent" : "text-ink/50"}`}>{x.h}</th>)}</tr></thead>
              <tbody>
                {pts.map((p) => (
                  <tr key={p.id}>
                    <td className="pr-2 whitespace-nowrap text-ink/75 sticky left-0 bg-paper max-w-[130px] truncate">{p.name}</td>
                    {p.days[day].hours.map((x) => {
                      const dw = A.days[day];
                      const inWin = dw.rainy ? x.h >= dw.firstRain && x.h <= dw.lastRain : false;
                      return <td key={x.h} title={`${p.name} ${hh(x.h)}: ${x.mm ?? "–"} mm, peluang ${x.prob ?? "–"}%`}
                        className={`w-4 h-5 rounded-[3px] ${inWin ? "outline outline-1 outline-[#2F4F6B]/25" : ""} ${x.past ? "opacity-40" : ""}`} style={{ background: cell(x) }} />;
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-ink/55">
            {[["#F3EEE3", "Kering"], ["#C9D6E1", "Mungkin"], ["#8FA9C0", "Hujan ringan"], ["#557795", "Sedang"], ["#2F4F6B", "Lebat"]].map(([c, l]) => (
              <span key={l} className="inline-flex items-center gap-1"><i className="inline-block w-3 h-3 rounded-[3px] border border-line" style={{ background: c }} />{l}</span>
            ))}
            <span>Garis tipis = jam hujan area · pudar = sudah lewat</span>
          </div>
        </>
      )}
      <p className="text-[11.5px] text-ink/45">{w.attribution}. Satu jam dihitung hujan bila ≥ {w.rule.mm} mm atau peluang ≥ {w.rule.prob}%. Jam hujan area = jam ketika ≥ {w.rule.areaShare}% titik hujan (minimal {w.rule.minHours} jam, antara jam buka dan {w.closeAt}.00). Jam hujan musim = median {w.rule.logDays} hari terakhir, setelah ada ≥ {w.rule.minDays} hari hujan.</p>

      <Sheet open={!!edit} onClose={() => setEdit(null)} title="Titik acuan cuaca" wide>
        {edit && (
          <div className="space-y-3">
            <p className="text-[13px] text-ink/60">Isi koordinat dari Google Maps (klik kanan titik → angka pertama lintang, kedua bujur). Pakai lokasi gerobak atau kios supaya prakiraan sesuai.</p>
            {edit.map((p, i) => (
              <div key={p.id || i} className="rounded-xl border border-line p-2.5 space-y-2">
                <div className="flex items-end gap-2">
                  <label className="flex-1"><span className="lbl">Nama</span><input className="field" value={p.name} onChange={(e) => setEdit(edit.map((x, k) => k === i ? { ...x, name: e.target.value } : x))} /></label>
                  <button className="w-11 h-11 shrink-0 rounded-xl border border-line flex items-center justify-center text-ink/60" aria-label={`Hapus ${p.name || "titik"}`} onClick={() => setEdit(edit.filter((_, k) => k !== i))}><Trash2 size={16} /></button>
                </div>
                <div className="grid grid-cols-3 gap-2">
                  <label><span className="lbl">Area</span><select className="field !px-2" value={p.area} onChange={(e) => setEdit(edit.map((x, k) => k === i ? { ...x, area: e.target.value } : x))}>
                    <option value="bandung">Bandung</option><option value="jakarta">Jabodetabek</option></select></label>
                  <label><span className="lbl">Lintang</span><input className="field num !px-2" inputMode="decimal" value={p.lat} onChange={(e) => setEdit(edit.map((x, k) => k === i ? { ...x, lat: e.target.value } : x))} /></label>
                  <label><span className="lbl">Bujur</span><input className="field num !px-2" inputMode="decimal" value={p.lon} onChange={(e) => setEdit(edit.map((x, k) => k === i ? { ...x, lon: e.target.value } : x))} /></label>
                </div>
              </div>
            ))}
            <div className="flex flex-wrap gap-2">
              <button className="btn-ghost" onClick={() => setEdit([...edit, { id: "", area, name: "", lat: "", lon: "" }])}><Plus size={16} />Tambah titik</button>
              <button className="btn-primary" disabled={saving} onClick={() => save({ points: edit })}><Save size={16} />{saving ? "Menyimpan…" : "Simpan titik"}</button>
              <button className="btn-ghost" disabled={saving} onClick={() => save({ reset: true })}><RotateCcw size={16} />Titik bawaan</button>
            </div>
          </div>
        )}
      </Sheet>
    </section>
  );
}
