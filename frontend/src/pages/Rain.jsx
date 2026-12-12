import { useEffect, useState } from "react";
import { CloudRain, Sun, Calculator, Save, SlidersHorizontal, AlertTriangle, Check, RotateCcw } from "lucide-react";
import { api, rp, pc, fmtDate } from "../lib";
import { Title, Loader, useToast, Sheet, Empty } from "../ui";
import { go } from "../App";
import { RainForecast } from "./Weather";

const AREAS = [["bandung", "Bandung Raya"], ["jakarta", "Jabodetabek"]];
const WIN = { kering: { icon: Sun, tone: "#B8741A", bg: "#F6E7C8", text: "Jam kering" }, hujan: { icon: CloudRain, tone: "#2F4F6B", bg: "#DCE5EC", text: "Jam hujan" },
  sepanjang: { icon: Check, tone: "#2F6B4A", bg: "#DCEADF", text: "Sepanjang hari" } };
const FIELDS = [
  ["start", "Mulai musim", "date"], ["end", "Selesai musim", "date"],
  ["openFrom", "Jam buka", "jam"], ["rainFrom", "Hujan mulai (manual)", "jam"], ["rainTo", "Hujan selesai (manual)", "jam"],
  ["sharePct", "Porsi penjualan di jam hujan", "%"], ["rainDayPct", "Peluang hari hujan", "%"], ["dropPct", "Penjualan turun saat hujan", "%"],
  ["dryHourSharePct", "Porsi penjualan di jam kering", "%"],
  ["upsizeOffRp", "Hemat naik porsi", "Rp"], ["bundleOffRp", "Hemat paket keju", "Rp"], ["frozenOffRp", "Hemat 3 pack Frozen", "Rp"],
];

function DayStrip({ c }) {
  const pos = (h) => `${((h - 6) / 18) * 100}%`;
  return (
    <div>
      <div className="relative h-12 rounded-2xl bg-[#E9E2D3] overflow-hidden" aria-label={`Jam kering ${c.openFrom}.00 sampai ${c.rainFrom}.00, jam hujan ${c.rainFrom}.00 sampai ${c.rainTo}.00`}>
        <div className="absolute inset-y-0 bg-[#F2D9A6]" style={{ left: pos(c.openFrom), width: `calc(${pos(c.rainFrom)} - ${pos(c.openFrom)})` }} />
        <div className="absolute inset-y-0 bg-[#9FB4C7]" style={{ left: pos(c.rainFrom), width: `calc(${pos(c.rainTo)} - ${pos(c.rainFrom)})`,
          backgroundImage: "repeating-linear-gradient(115deg, rgba(255,255,255,.35) 0 2px, transparent 2px 9px)" }} />
        {c.rainFrom - c.openFrom >= 3 && <div className="absolute inset-y-0 flex items-center gap-1.5 px-2 text-[12.5px] font-bold text-[#7A4E0E]" style={{ left: pos(c.openFrom) }}><Sun size={15} />Kering</div>}
        {c.rainFrom - c.openFrom >= 1 && c.rainFrom - c.openFrom < 3 && <div className="absolute inset-y-0 flex items-center justify-center text-[#7A4E0E]" style={{ left: pos(c.openFrom), width: `calc(${pos(c.rainFrom)} - ${pos(c.openFrom)})` }}><Sun size={15} /></div>}
        {c.rainTo - c.rainFrom >= 3 ? <div className="absolute inset-y-0 flex items-center gap-1.5 px-2 text-[12.5px] font-bold text-[#1E3446]" style={{ left: pos(c.rainFrom) }}><CloudRain size={15} />Hujan</div>
          : <div className="absolute inset-y-0 flex items-center justify-center text-[#1E3446]" style={{ left: pos(c.rainFrom), width: `calc(${pos(c.rainTo)} - ${pos(c.rainFrom)})` }}><CloudRain size={15} /></div>}
      </div>
      <div className="relative h-5 text-[11px] text-ink/55 num">
        {[6, 9, 12, 15, 18, 21, 24].map((h) => <span key={h} className="absolute -translate-x-1/2" style={{ left: pos(h) }}>{String(h).padStart(2, "0")}</span>)}
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-1 mt-1 text-[13px]">
        <span className="inline-flex items-center gap-1.5"><i className="inline-block w-3 h-3 rounded-sm bg-[#F2D9A6]" />Kering <b className="num">{String(c.openFrom).padStart(2, "0")}.00–{String(c.rainFrom).padStart(2, "0")}.00</b></span>
        <span className="inline-flex items-center gap-1.5"><i className="inline-block w-3 h-3 rounded-sm bg-[#9FB4C7]" />Hujan <b className="num">{String(c.rainFrom).padStart(2, "0")}.00–{String(c.rainTo).padStart(2, "0")}.00</b></span>
      </div>
    </div>
  );
}

function Option({ o, menuOnly, canSave, onOpen, onSave, saved }) {
  return (
    <div className="rounded-2xl border border-line bg-white/55 p-3">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="text-[12px] font-semibold text-ink/55">{o.platformLabel}{!o.verified && o.channelType !== "offline" ? " · tarif belum diverifikasi" : ""}</div>
          <div className="font-bold text-[15px] leading-snug">{o.label}</div>
        </div>
        <span className={`shrink-0 rounded-full px-2.5 py-0.5 text-[12px] font-bold ${o.ok ? "bg-[#DCEADF] text-ok" : "bg-blush text-bata"}`}>
          {o.ok ? "Lolos batas" : `Di bawah ${o.floorPct}%`}</span>
      </div>
      <div className="mt-2 flex flex-wrap items-end gap-x-5 gap-y-1 text-[13px]">
        <div><div className="text-ink/55">{menuOnly ? "Harga" : "Harga promo"}</div>
          <div className="font-bold num text-[15px]">{rp(o.customerPays)}{!menuOnly && <span className="ml-1.5 font-normal text-ink/45 line-through">{rp(o.listPrice)}</span>}</div></div>
        <div><div className="text-ink/55">CM</div><div className="font-bold num text-[15px]">{rp(o.cm)} <span className={o.ok ? "text-ok" : "text-bata"}>({pc(o.cmPct)})</span></div></div>
      </div>
      {o.upsell && (
        <p className="mt-2 text-[12.5px] text-ink/70">
          Naik dari {o.upsell.smallName}: tambah CM {rp(o.upsell.gain)} per pembeli. Impas bila ada{" "}
          <b className="num">{o.upsell.breakeven == null ? "–" : o.upsell.breakeven.toLocaleString("id-ID")}</b> pembeli naik porsi untuk tiap 1 pembeli porsi besar lama.
          {o.note ? ` ${o.note}` : ""}</p>
      )}
      {o.withDiscount10 && (
        <p className="mt-2 text-[12.5px] text-ink/70">Kalau diberi diskon 10% dari kantong sendiri: CM {rp(o.withDiscount10.cm)} ({pc(o.withDiscount10.cmPct)})
          {o.withDiscount10.ok ? ", masih di atas batas." : ", di bawah batas online food."}</p>
      )}
      {!menuOnly && (
        <div className="mt-2 text-[12.5px] text-ink/60">
          Usulan tanggal {fmtDate(o.periodStart)} – {fmtDate(o.periodEnd)}
          {o.clashes.length > 0 && <> · digeser karena {o.clashes.map((x) => x.nama).join(", ")}</>}
          {o.late && <span className="text-bata"> · tidak ada slot kosong di musim ini</span>}
        </div>
      )}
      {!menuOnly && canSave && (
        <div className="mt-2.5 flex flex-wrap gap-2">
          <button className="btn-soft !min-h-[38px] !text-[13px]" onClick={() => onOpen(o)}><Calculator size={15} />Buka di kalkulator</button>
          <button className="btn-ghost !min-h-[38px] !text-[13px]" disabled={!!saved} onClick={() => onSave(o)}>
            {saved ? <><Check size={15} />Tersimpan</> : <><Save size={15} />Simpan draft</>}</button>
        </div>
      )}
    </div>
  );
}

export default function Rain({ st, reload }) {
  const toast = useToast();
  const [area, setArea] = useState("bandung");
  const [d, setD] = useState(null);
  const [edit, setEdit] = useState(null);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState({});
  const [showAll, setShowAll] = useState({});
  const canSave = st.user.isAdmin || ["head", "planner", "channel_pic"].includes(st.user.perm);

  useEffect(() => {
    let live = true;
    setD(null);
    api(`/rain?area=${area}`).then((r) => live && setD(r)).catch((e) => toast(e.message, "bad"));
    return () => { live = false; };
  }, [area]); // eslint-disable-line

  const open = (o) => { sessionStorage.setItem("crk_prefill", JSON.stringify(o.promo)); go("/hitung"); };
  const save = async (o) => {
    try {
      const p = await api("/promos", { method: "POST", body: o.promo });
      setSaved((s) => ({ ...s, [o.platformProfileId + o.label + o.promo.nama]: p.id })); toast("Tersimpan sebagai draft"); reload();
    } catch (e) { toast(e.message, "bad"); }
  };
  const submit = async (body) => {
    setBusy(true);
    try { const r = await api("/rain", { method: "PUT", body: { ...body, area } }); setD(r); setEdit(null); toast(body.reset ? "Asumsi kembali ke bawaan" : "Asumsi tersimpan"); }
    catch (e) { toast(e.message, "bad"); } finally { setBusy(false); }
  };

  if (!d) return <div className="card"><Loader text="Menghitung usulan musim hujan…" /></div>;
  const c = d.config, se = d.season, im = d.impact;

  return (
    <div className="space-y-4">
      <Title a="Musim" b="hujan" sub="Asumsi jam hujan, perkiraan dampaknya ke gerobak, dan promo per jendela jam"
        right={d.canEdit && <button className="btn-soft" aria-label="Ubah asumsi" onClick={() => setEdit({ ...c, rainFrom: c.manualFrom, rainTo: c.manualTo })}><SlidersHorizontal size={16} />Ubah asumsi</button>} />

      <div>
      <span className="lbl">Harga dan margin untuk area</span>
      <div className="grid grid-cols-2 gap-2 max-w-sm">
        {AREAS.map(([k, l]) => (
          <button key={k} type="button" aria-pressed={area === k} onClick={() => setArea(k)}
            className={`h-11 rounded-xl font-semibold border ${area === k ? "bg-bata text-cream border-bata" : "border-line bg-white/60"}`}>{l}</button>
        ))}
      </div>
      </div>

      <RainForecast area={area} canEdit={d.canEdit} />

      <section className="card p-4 space-y-3">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div className="font-extrabold text-[17px]">{fmtDate(se.start)} – {fmtDate(se.end)}</div>
          <div className="text-[13px] text-ink/60">
            {se.status === "berjalan" ? `Sedang berjalan, sisa ${se.daysLeft} hari` : se.status === "belum" ? `Mulai ${fmtDate(se.start)}` : "Musim sudah lewat"}
            {c.custom ? ` · asumsi diubah ${c.updatedBy || ""}` : c.rainSource === "prakiraan" ? " · jam dari prakiraan" : " · asumsi bawaan"}
          </div>
        </div>
        <DayStrip c={c} />
        <p className="text-[12.5px] text-ink/60 -mt-1">
          {c.rainSource === "prakiraan"
            ? <>Jam hujan <b>{se.rainHours}</b> mengikuti prakiraan cuaca: median {c.basis.rainyDays} hari hujan ({fmtDate(c.basis.first)} – {fmtDate(c.basis.last)}). Asumsi manual {String(c.manualFrom).padStart(2, "0")}.00–{String(c.manualTo).padStart(2, "0")}.00 jadi cadangan.</>
            : c.follow
              ? <>Memakai asumsi manual {se.rainHours} sampai prakiraan mencatat minimal {c.basis?.need ?? 2} hari hujan di area ini (sekarang {c.basis?.rainyDays ?? 0}).</>
              : <>Memakai asumsi manual {se.rainHours}. Ikuti prakiraan cuaca bisa dinyalakan di Ubah asumsi.</>}
        </p>
        <div className="grid sm:grid-cols-3 gap-3">
          <div className="rounded-2xl bg-white/55 border border-line p-3">
            <div className="text-[12.5px] text-ink/60">Penjualan gerobak turun</div>
            <div className="text-[26px] font-extrabold text-bata num leading-tight">{im.lossPct.toLocaleString("id-ID")}%</div>
            <div className="text-[12px] text-ink/55">{c.sharePct}% di jam hujan × hujan {c.rainDayPct}% hari × turun {c.dropPct}%</div>
          </div>
          <div className="rounded-2xl bg-white/55 border border-line p-3">
            <div className="text-[12.5px] text-ink/60">Per hari (semua area)</div>
            <div className="text-[22px] font-extrabold num leading-tight">{rp(im.lossPerDay)}</div>
            <div className="text-[12px] text-ink/55">dari revenue gerobak ±{rp(im.dailyRevenue)} per hari</div>
          </div>
          <div className="rounded-2xl bg-white/55 border border-line p-3">
            <div className="text-[12.5px] text-ink/60">Sisa musim ({se.daysLeft} hari)</div>
            <div className="text-[22px] font-extrabold num leading-tight">{rp(im.lossLeft)}</div>
            <div className="text-[12px] text-ink/55">satu musim penuh {rp(im.lossSeason)}</div>
          </div>
        </div>
        <div className="flex gap-2 rounded-2xl bg-[#F6E7C8] px-3 py-2 text-[13px]">
          <AlertTriangle size={16} className="shrink-0 mt-0.5 text-[#8A5A12]" />
          <span>Angka ini gambaran dari asumsi, belum dari data POS per jam. Revenue gerobak dihitung dari baseline (jumlah gerobak × buka × transaksi × AOV).</span>
        </div>
      </section>

      {d.plays.map((p) => {
        const w = WIN[p.window] || WIN.sepanjang; const I = w.icon;
        const opts = p.options;
        const many = opts.length > 2 && !showAll[p.key];
        const list = many ? opts.slice(0, 2) : opts;
        return (
          <section key={p.key} className="card p-4 space-y-3">
            <div className="flex items-start gap-3">
              <span className="shrink-0 w-10 h-10 rounded-full flex items-center justify-center" style={{ background: w.bg, color: w.tone }}><I size={20} /></span>
              <div className="min-w-0">
                <div className="font-extrabold text-[17px] leading-tight">{p.title}</div>
                <div className="text-[13px] font-semibold" style={{ color: w.tone }}>{p.hours} · {p.mechanism}</div>
              </div>
            </div>
            <p className="text-[14px] text-ink/75">{p.why}</p>
            <p className="text-[12.5px] text-ink/55">{p.check}</p>
            {!opts.length ? <Empty title="Tidak ada produk yang cocok" text="Produk atau channel untuk usulan ini belum tersedia di area ini." /> : (
              <div className="grid md:grid-cols-2 gap-2.5">
                {list.map((o) => <Option key={o.platformProfileId + o.label} o={o} menuOnly={p.menuOnly} canSave={canSave} onOpen={open} onSave={save}
                  saved={!p.menuOnly && saved[o.platformProfileId + o.label + o.promo.nama]} />)}
              </div>
            )}
            {many && <button className="btn-ghost !min-h-[38px] !text-[13px]" onClick={() => setShowAll((s) => ({ ...s, [p.key]: true }))}>Tampilkan {opts.length - 2} pilihan lain</button>}
          </section>
        );
      })}

      <section className="card p-4">
        <ul className="text-[13px] text-ink/65 space-y-1 list-disc pl-5">{d.notes.map((n) => <li key={n}>{n}</li>)}</ul>
      </section>

      <Sheet open={!!edit} onClose={() => setEdit(null)} title="Asumsi musim hujan">
        {edit && (
          <div className="space-y-3">
            <div className="grid grid-cols-2 gap-3">
              {FIELDS.map(([k, l, t]) => (
                <label key={k} className={t === "date" ? "" : ""}>
                  <span className="lbl">{l}{t === "%" ? " (%)" : t === "Rp" ? " (Rp)" : t === "jam" ? " (jam)" : ""}</span>
                  <input className="field num" type={t === "date" ? "date" : "number"} inputMode={t === "date" ? undefined : "numeric"} value={edit[k] ?? ""}
                    onChange={(e) => setEdit({ ...edit, [k]: e.target.value })} />
                </label>
              ))}
            </div>
            <label className="flex items-start gap-3 rounded-xl border border-line bg-white/55 p-3 cursor-pointer">
              <input type="checkbox" className="mt-1 w-5 h-5 accent-[#B3261E]" checked={!!edit.follow} onChange={(e) => setEdit({ ...edit, follow: e.target.checked })} />
              <span><b className="text-[14px]">Jam hujan ikuti prakiraan cuaca</b>
                <span className="block text-[12.5px] text-ink/60">Jam mulai dan selesai hujan diambil dari median hari hujan 30 hari terakhir per area. Jam hujan di bawah hanya dipakai bila datanya belum cukup.</span></span>
            </label>
            <p className="text-[12.5px] text-ink/55">Perubahan tercatat di Riwayat perubahan. Jam memakai format 24 jam (15 = 15.00).</p>
            <div className="flex flex-wrap gap-2">
              <button className="btn-primary" disabled={busy} onClick={() => submit({ ...Object.fromEntries(FIELDS.map(([k]) => [k, edit[k]])), follow: !!edit.follow })}><Save size={17} />{busy ? "Menyimpan…" : "Simpan asumsi"}</button>
              {c.custom && <button className="btn-ghost" disabled={busy} onClick={() => submit({ reset: true })}><RotateCcw size={16} />Kembalikan bawaan</button>}
            </div>
          </div>
        )}
      </Sheet>
    </div>
  );
}
