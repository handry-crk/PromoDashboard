import { useCallback, useEffect, useRef, useState } from "react";
import { api, rp, rpShort, num, STATUS } from "../lib";
import { Badge, Loader, useToast } from "../ui";

const TOTAL = 6;
const PRINT_CSS = `@media print {
  @page { size: A4 landscape; margin: 9mm }
  html, body { background: white !important }
  header, nav, .no-print, .fixed, .sticky { display: none !important }
  main, .min-h-screen { padding: 0 !important; max-width: none !important; min-height: 0 !important }
  .dk-slide { break-after: page; break-inside: avoid; border: 0 !important; background: white !important; min-height: 0 !important; margin: 0 !important; padding: 0 !important }
  .dk-slide:last-of-type { break-after: auto }
  .dk-slide .scroll-x { overflow: visible !important }
  .dk-slide .th, .dk-slide .td { padding: 4px 6px !important; font-size: 10px !important }
  body { -webkit-print-color-adjust: exact; print-color-adjust: exact }
}`;
const BULAN = ["Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus", "September", "Oktober", "November", "Desember"];
const monthLabel = (m) => (m ? `${BULAN[+m.slice(5) - 1]} ${m.slice(0, 4)}` : "");
const shiftMonth = (m, n) => { const d = new Date(+m.slice(0, 4), +m.slice(5) - 1 + n, 1); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`; };
const thisMonth = () => shiftMonth(`${new Date().getFullYear()}-${String(new Date().getMonth() + 1).padStart(2, "0")}`, 0);
const shortDate = (d) => (d ? new Date(d).toLocaleDateString("id-ID", { day: "numeric", month: "short" }) : "–");
const SM = "hidden sm:table-cell print:table-cell";
const dec = (v, d = 1) => v.toLocaleString("id-ID", { maximumFractionDigits: d });
const val = (m, v = m.value) => (v == null ? "–" : m.unit === "Rp" ? rpShort(v) : m.unit === "%" ? `${dec(v)}%` : num(v));

/** Naik/turun dibanding bulan sebelumnya; selalu dengan teks, warna hanya bila arah baik/buruknya jelas. */
function Delta({ m, prevLabel }) {
  if (m.value == null) return <span className="text-[12px] text-ink/60">Belum ada data bulan ini</span>;
  if (m.prev == null) return <span className="text-[12px] text-ink/60">{m.agg === "last" ? "Posisi saat ini" : `${prevLabel}: belum ada data`}</span>;
  // Bulan berjalan belum sebanding dengan bulan penuh; persen terhadap nol atau minus menyesatkan: tampilkan angka pembanding saja.
  if (m.partial || (m.unit !== "%" && m.unit !== "skor" && m.prev <= 0)) return <span className="text-[12px] text-ink/60">{prevLabel}: {val(m, m.prev)}{m.partial ? " (sebulan penuh)" : ""}</span>;
  const diff = m.value - m.prev;
  if (diff === 0) return <span className="text-[12px] text-ink/60">Sama dengan {prevLabel}</span>;
  const up = diff > 0;
  const size = m.unit === "%" || m.unit === "skor" ? `${dec(Math.abs(diff))} poin` : `${dec(Math.abs(diff) / Math.abs(m.prev) * 100)}%`;
  const good = m.better === "none" ? null : up === (m.better === "up");
  return (
    <span className={`text-[12px] font-bold ${good === true ? "text-ok" : good === false ? "text-bata" : "text-ink"}`}>
      {up ? "▲ Naik" : "▼ Turun"} {size} <span className="font-normal text-ink/60">vs {prevLabel} ({val(m, m.prev)})</span>
    </span>
  );
}

function Slide({ n, active, showAll, kicker, title, children }) {
  return (
    <section data-testid={`slide-${n}`} aria-hidden={!active && !showAll}
      className={`dk-slide card flex-col p-5 sm:p-8 ${active || showAll ? "flex" : "hidden print:flex"} ${showAll ? "mb-5" : "min-h-[calc(100dvh-330px)] sm:min-h-[calc(100dvh-290px)]"}`}>
      <div className="mb-5 flex items-end justify-between gap-4 border-b-2 border-bata pb-3">
        <div className="min-w-0">
          <div className="text-[11px] font-bold uppercase tracking-[.12em] text-ink/60">{kicker}</div>
          <h2 className="text-[24px] sm:text-[30px] font-extrabold leading-tight text-bata">{title}</h2>
        </div>
        <div className="whitespace-nowrap text-[12px] num text-ink/60">{n} / {TOTAL}</div>
      </div>
      <div className="min-h-0 flex-1">{children}</div>
    </section>
  );
}

const Tag = ({ children }) => <span className="inline-flex rounded-full border border-line bg-white/70 px-2.5 py-0.5 text-[12px] font-semibold">{children}</span>;

function Big({ m, prevLabel }) {
  const bad = m.better === "down" && m.value > 0 && ["marginTraps", "waitingActual"].includes(m.key);
  return (
    <div className="rounded-2xl border border-line bg-white/60 p-4" data-testid={`big-${m.key}`}>
      <div className="text-[12px] sm:text-[13px] font-semibold text-ink/60">{m.label}</div>
      <div className={`my-2 whitespace-nowrap text-[clamp(1.35rem,3vw,2.2rem)] font-extrabold leading-none num ${bad ? "text-bata" : "text-ink"}`}>{val(m)}</div>
      <Delta m={m} prevLabel={prevLabel} />
    </div>
  );
}

/** Jumlah promo berjalan per bulan (batang) dengan pencapaian rata-rata di bawahnya. Tanpa library grafik supaya cetakan sama dengan layar. */
function Trend({ data }) {
  const max = Math.max(1, ...data.map((d) => d.promoActive || 0));
  return (
    <div>
      <div className="flex h-44 items-end gap-2 border-b border-line sm:h-56 sm:gap-5" role="img" aria-label="Promo berjalan per bulan">
        {data.map((d) => (
          <div key={d.month} className="flex h-full min-w-0 flex-1 flex-col items-center justify-end">
            <div className="mb-1 text-[12px] font-extrabold num">{d.promoActive}</div>
            <div className="w-3/5 max-w-[64px] rounded-t-md bg-bata" style={{ height: `${d.promoActive ? Math.max(3, Math.round(d.promoActive / max * 82)) : 0}%` }} />
          </div>
        ))}
      </div>
      <div className="mt-2 flex gap-2 sm:gap-5">
        {data.map((d) => (
          <div key={d.month} className="min-w-0 flex-1 text-center">
            <div className="text-[12px] font-bold">{BULAN[+d.month.slice(5) - 1].slice(0, 3)} {d.month.slice(2, 4)}</div>
            <div className="truncate text-[11px] text-ink/70">Selesai {d.promoDone}</div>
            <div className="truncate text-[11px] num" style={{ color: d.achievementPct == null ? "#8A8172" : d.achievementPct >= 100 ? "#2F6B4A" : d.achievementPct >= 80 ? "#B8741A" : "#B42F27" }}>{d.achievementPct == null ? "–" : `${dec(d.achievementPct, 0)}% target`}</div>
            <div className="truncate text-[11px] num text-ink/70">{d.contribution ? rpShort(d.contribution) : "–"}</div>
          </div>
        ))}
      </div>
      <p className="mt-4 text-[12px] text-ink/60">Batang: jumlah promo berjalan. Di bawahnya: promo selesai, pencapaian rata-rata terhadap target, dan contribution aktual yang diisi di bulan itu.</p>
    </div>
  );
}

function Notes({ month, notes, onSaved }) {
  const toast = useToast();
  const [f, setF] = useState(notes);
  const [busy, setBusy] = useState(false);
  useEffect(() => { setF(notes); }, [notes, month]);
  const dirty = ["highlights", "issues", "decisions"].some((k) => (f[k] || "") !== (notes[k] || ""));
  const save = async () => {
    setBusy(true);
    try { onSaved(await api(`/direksi/notes?month=${month}`, { method: "PUT", body: { highlights: f.highlights, issues: f.issues, decisions: f.decisions } })); toast("Catatan meeting tersimpan"); }
    catch (e) { toast(e.message, "bad"); }
    setBusy(false);
  };
  const box = (k, label, hint) => (
    <div className="min-w-0">
      <label className="lbl !text-[14px] !text-ink" htmlFor={`note-${k}`}>{label}</label>
      <textarea id={`note-${k}`} className="field min-h-[150px] print:hidden" maxLength={4000} placeholder={hint} value={f[k] || ""} onChange={(e) => setF((p) => ({ ...p, [k]: e.target.value }))} />
      <div className="hidden min-h-[60px] whitespace-pre-wrap break-words text-[13px] print:block">{f[k] || "–"}</div>
    </div>
  );
  return (
    <div>
      <div className="grid gap-4 md:grid-cols-3 print:grid-cols-3">
        {box("highlights", "Sorotan", "Hal utama yang disampaikan ke direksi")}
        {box("issues", "Kendala", "Hambatan dan support yang dibutuhkan")}
        {box("decisions", "Keputusan", "Keputusan direksi, pemilik, dan tenggat")}
      </div>
      <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
        <span className="text-[12px] text-ink/60">{notes.updatedAt ? `Terakhir disimpan ${new Date(notes.updatedAt).toLocaleString("id-ID", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })} oleh ${notes.updatedBy}.` : "Belum ada catatan untuk bulan ini."}</span>
        <button className="btn-primary no-print" onClick={save} disabled={busy || !dirty}>{busy ? "Menyimpan…" : dirty ? "Simpan catatan" : "Tersimpan"}</button>
      </div>
    </div>
  );
}

export default function Direksi() {
  const toast = useToast();
  const [month, setMonth] = useState(thisMonth());
  const [d, setD] = useState(null);
  const [error, setError] = useState("");
  const [idx, setIdx] = useState(0);
  const [showAll, setShowAll] = useState(false);
  const [isFull, setIsFull] = useState(false);
  const root = useRef(null);

  useEffect(() => {
    let live = true; setError("");
    api(`/direksi/report?month=${month}`).then((x) => { if (live) setD(x); }).catch((e) => { if (live) { setError(e.message); toast(e.message, "bad"); } });
    return () => { live = false; };
  }, [month]); // eslint-disable-line

  const go = useCallback((n) => setIdx((i) => Math.max(0, Math.min(TOTAL - 1, typeof n === "function" ? n(i) : n))), []);
  useEffect(() => {
    const onKey = (e) => {
      if (["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) return;
      if (["ArrowRight", "PageDown"].includes(e.key)) { e.preventDefault(); go((i) => i + 1); }
      else if (["ArrowLeft", "PageUp"].includes(e.key)) { e.preventDefault(); go((i) => i - 1); }
    };
    const onFs = () => setIsFull(!!document.fullscreenElement);
    window.addEventListener("keydown", onKey); document.addEventListener("fullscreenchange", onFs);
    return () => { window.removeEventListener("keydown", onKey); document.removeEventListener("fullscreenchange", onFs); };
  }, [go]);
  const toggleFull = () => { try { document.fullscreenElement ? document.exitFullscreen() : root.current?.requestFullscreen?.(); } catch { /* browser tidak mendukung */ } };

  const ready = d && d.month === month;
  const slide = (n) => ({ n, active: idx === n - 1, showAll });
  const prevLabel = ready ? monthLabel(d.prevMonth) : "";
  const M = ready ? Object.fromEntries(d.metrics.map((m) => [m.key, m])) : {};
  const LVL = { bad: ["border-bata", "Perlu tindakan"], warn: ["border-warn", "Perlu dicek"] };
  const R = ({ children, bad, sm }) => <td className={`td num text-right whitespace-nowrap ${bad ? "font-bold text-bata" : ""} ${sm ? SM : ""}`}>{children}</td>;
  const pill = "inline-flex h-10 items-center rounded-full border border-line bg-white/70";

  return (
    <div ref={root} className={isFull ? "overflow-y-auto bg-cream p-4" : ""}>
      <style>{PRINT_CSS}</style>
      <div className="no-print">
        <h2 className="title"><b>Report</b> Direksi</h2>
        <p className="mb-3 text-[13px] text-ink/60">Bahan meeting direksi per bulan. Angka diambil dari promo, hasil aktual, dan skor yang sudah ada di dashboard ini.</p>
        <div className="mb-4 flex flex-wrap items-center gap-2">
          <div className={pill}>
            <button className="h-10 w-10 text-[18px]" onClick={() => { setMonth(shiftMonth(month, -1)); go(0); }} aria-label="Bulan sebelumnya">‹</button>
            <span className="min-w-[124px] px-1 text-center text-[14px] font-bold">{monthLabel(month)}</span>
            <button className="h-10 w-10 text-[18px]" onClick={() => { setMonth(shiftMonth(month, 1)); go(0); }} aria-label="Bulan berikutnya">›</button>
          </div>
          <div className={pill}>
            <button className="h-10 w-10 text-[18px] disabled:opacity-40" onClick={() => go((i) => i - 1)} disabled={showAll || idx === 0} aria-label="Slide sebelumnya">‹</button>
            <span className="w-14 text-center text-[12px] num" data-testid="slide-pos">{showAll ? "semua" : `${idx + 1} / ${TOTAL}`}</span>
            <button className="h-10 w-10 text-[18px] disabled:opacity-40" onClick={() => go((i) => i + 1)} disabled={showAll || idx === TOTAL - 1} aria-label="Slide berikutnya">›</button>
          </div>
          <button className="btn-ghost" onClick={() => setShowAll((s) => !s)}>{showAll ? "Mode slide" : "Lihat semua"}</button>
          <button className="btn-ghost !hidden md:!inline-flex" onClick={toggleFull}>{isFull ? "Keluar layar penuh" : "Layar penuh"}</button>
          <button className="btn-primary" onClick={() => window.print()} disabled={!ready}>Cetak / PDF</button>
        </div>
      </div>
      {!ready ? (error ? <div className="card p-6 text-[15px]">{error}</div> : <Loader text="Menyiapkan report…" />) : (
        <>
          <Slide {...slide(1)} kicker="Cimol Bojot AA · Promo Calculator" title="Ringkasan Periode">
            <div className="mb-4 flex flex-wrap gap-2">
              <Tag>Periode: {monthLabel(d.month)}</Tag>
              <Tag>Pembanding: {prevLabel}</Tag>
              <Tag>Data per {d.today.split("-").reverse().join("/")}</Tag>
              {d.isCurrent && <Tag>Bulan berjalan</Tag>}
            </div>
            <div className="grid grid-cols-2 gap-3 lg:grid-cols-3 print:grid-cols-3" data-testid="direksi-tiles">
              {["promoActive", "promoDone", "achievementPct", "contribution", "avgHealthScore", "marginTraps"].map((k) => M[k] && <Big key={k} m={M[k]} prevLabel={prevLabel} />)}
            </div>
            <p className="mt-4 text-[13px] text-ink/60">
              Promo Star <b className="text-ink">{val(M.stars)}</b> · Terjadwal belum mulai <b className="text-ink">{num(d.scheduled)}</b>
              {d.isCurrent && <> · Menunggu approval <b className="text-ink">{val(M.pendingApproval)}</b> · Belum diisi hasil aktual <b className={M.waitingActual.value ? "text-bata" : "text-ink"}>{val(M.waitingActual)}</b> · Biaya platform belum diverifikasi <b className="text-ink">{val(M.unverifiedPlatforms)}</b></>}.
              {" "}Pencapaian dan contribution baru terisi setelah hasil aktual promo diinput.
            </p>
          </Slide>

          <Slide {...slide(2)} kicker="Tren" title="Promo 6 Bulan Terakhir">
            <Trend data={d.trend} />
          </Slide>

          <Slide {...slide(3)} kicker="Rincian" title={`Promo ${monthLabel(d.month)}`}>
            {!d.promos.length ? <p className="text-[14px] text-ink/60">Tidak ada promo yang disetujui, berjalan, atau selesai di bulan ini.</p> : (
              <div className="scroll-x rounded-2xl border border-line">
                <table className="w-full border-collapse">
                  <thead><tr>{[["Kode", 1], ["Promo", 0], ["Periode", 1], ["Status", 0], ["Kesehatan", 1], ["Kuadran", 1], ["Gate", 1]].map(([h, sm]) => <th key={h} className={`th whitespace-nowrap ${sm ? SM : ""}`}>{h}</th>)}<th className="th whitespace-nowrap text-right">Capaian</th><th className={`th whitespace-nowrap text-right ${SM}`}>Contribution</th></tr></thead>
                  <tbody>
                    {d.promos.map((p, i) => (
                      <tr key={i}>
                        <td className={`td whitespace-nowrap num ${SM}`}>{p.kode || "–"}</td>
                        <td className="td sm:min-w-[120px]"><b>{p.nama}</b><div className="text-[12px] text-ink/60">{p.platform} · {p.mechanism}</div><div className="text-[12px] text-ink/60 sm:hidden print:hidden">{p.kode} · {shortDate(p.periodStart)} – {shortDate(p.periodEnd)}{p.contribution != null ? ` · ${rpShort(p.contribution)}` : ""}</div><div className="mt-1 flex flex-wrap gap-1 sm:hidden print:hidden">{p.health && <Badge label={p.health} />}{p.quadrant && <Badge label={p.quadrant} />}{p.gate && <Badge label={p.gate} />}</div></td>
                        <td className={`td whitespace-nowrap text-[13px] ${SM}`}>{shortDate(p.periodStart)} – {shortDate(p.periodEnd)}</td>
                        <td className="td sm:whitespace-nowrap">{STATUS[p.status] || p.status}{p.waitingActual && <div className="text-[12px] font-bold text-bata">Belum diisi hasil</div>}</td>
                        <td className={`td ${SM}`}>{p.health ? <Badge label={p.health} /> : "–"}</td>
                        <td className={`td ${SM}`}>{p.quadrant ? <Badge label={p.quadrant} /> : "–"}</td>
                        <td className={`td ${SM}`}>{p.gate ? <Badge label={p.gate} /> : "–"}</td>
                        <R bad={p.achievement != null && p.achievement < 0.8}>{p.achievement == null ? "–" : `${dec(p.achievement * 100, 0)}%`}</R>
                        <td className={`td num text-right whitespace-nowrap ${SM}`}>{p.contribution == null ? "–" : rpShort(p.contribution)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <p className="mt-2 text-[12px] text-ink/60">Kesehatan, kuadran, dan gate memakai area dengan skor terendah. <span className="no-print sm:hidden">Kolom lain tampil di layar lebar dan di cetakan.</span></p>
          </Slide>

          <Slide {...slide(4)} kicker="Rincian" title="Per Channel">
            {!d.byChannel.length ? <p className="text-[14px] text-ink/60">Belum ada promo di bulan ini.</p> : (
              <div className="scroll-x rounded-2xl border border-line">
                <table className="w-full border-collapse">
                  <thead><tr><th className="th">Channel</th>{[["Promo", 0], ["Berjalan", 1], ["Selesai", 1], ["Skor", 0], ["Capaian", 0], ["Contribution", 1]].map(([h, sm]) => <th key={h} className={`th whitespace-nowrap text-right ${sm ? SM : ""}`}>{h}</th>)}</tr></thead>
                  <tbody>
                    {d.byChannel.map((c) => (
                      <tr key={c.channel}><td className="td font-bold">{c.channel}<div className="text-[12px] font-normal text-ink/60 sm:hidden print:hidden">{num(c.running)} berjalan · {num(c.done)} selesai{c.contribution ? ` · ${rpShort(c.contribution)}` : ""}</div></td><R>{num(c.promos)}</R><R sm>{num(c.running)}</R><R sm>{num(c.done)}</R><R>{c.avgHealthScore ?? "–"}</R>
                        <R bad={c.achievementPct != null && c.achievementPct < 80}>{c.achievementPct == null ? "–" : `${dec(c.achievementPct, 0)}%`}</R><R sm>{c.contribution ? rp(c.contribution) : "–"}</R></tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <p className="mt-2 text-[12px] text-ink/60">Pencapaian = rata-rata pencapaian target promo yang selesai di bulan ini. Skor kesehatan 0–100 dari kalkulator promo.</p>
          </Slide>

          <Slide {...slide(5)} kicker="Tindak lanjut" title="Perlu Perhatian">
            {!d.attention.length ? <p className="text-[14px]">Tidak ada promo yang menunggu hasil aktual, gate HOLD, Margin Trap, atau pencapaian di bawah 80% di bulan ini.</p> : (
              <ul className="grid gap-2 lg:grid-cols-2 print:grid-cols-2" data-testid="direksi-attention">
                {d.attention.map((a, i) => (
                  <li key={i} className={`rounded-r-lg border-l-4 bg-white/60 px-3 py-2 ${LVL[a.level]?.[0] || "border-line"}`}>
                    <div className="flex flex-wrap items-baseline justify-between gap-2"><span className="text-[14px] font-bold">{a.title}</span><span className="text-[11px] font-bold text-ink/60">{LVL[a.level]?.[1]}</span></div>
                    <div className="text-[13px]">{a.detail}</div>
                  </li>
                ))}
              </ul>
            )}
            {d.attentionCount > d.attention.length && <p className="mt-2 text-[12px] text-ink/60">Ditampilkan {d.attention.length} dari {d.attentionCount} butir.</p>}
          </Slide>

          <Slide {...slide(6)} kicker="Penutup" title="Catatan & Keputusan Meeting">
            <Notes month={d.month} notes={d.notes} onSaved={(n) => setD({ ...d, notes: n })} />
          </Slide>

          {!showAll && (
            <div className="no-print mt-3 flex justify-center gap-1.5" role="tablist" aria-label="Pilih slide">
              {Array.from({ length: TOTAL }, (_, i) => (
                <button key={i} role="tab" aria-selected={i === idx} aria-label={`Slide ${i + 1}`} onClick={() => go(i)} className="flex h-6 items-center px-1">
                  <span className={`block h-2.5 rounded-full transition-all ${i === idx ? "w-7 bg-bata" : "w-2.5 bg-line"}`} />
                </button>
              ))}
            </div>
          )}
          <p className="no-print mt-2 hidden text-center text-[11px] text-ink/60 md:block">Tombol panah ← → di keyboard untuk pindah slide.</p>
        </>
      )}
    </div>
  );
}
