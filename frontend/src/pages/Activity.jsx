import { useEffect, useMemo, useState } from "react";
import { LogIn, LogOut, ShieldAlert, Eye, KeyRound, Download } from "lucide-react";
import { api } from "../lib";
import { Title, Loader, Empty, useToast } from "../ui";

const ICON = { login: LogIn, logout: LogOut, login_gagal: ShieldAlert, halaman: Eye, aktivasi: KeyRound };
const TONE = { login_gagal: "bg-blush text-bata", login: "bg-[#DCE9DF] text-[#234F37]", aktivasi: "bg-[#DCE9DF] text-[#234F37]", logout: "bg-cream text-ink/70", halaman: "bg-[#E4E8EE] text-[#2F4F6B]" };
const dmy = (ymd) => (ymd ? `${ymd.slice(8, 10)}/${ymd.slice(5, 7)}/${ymd.slice(0, 4)}` : "");
const dayKey = (ymd) => new Date(ymd + "T12:00:00").toLocaleDateString("id-ID", { weekday: "long", day: "numeric", month: "long", year: "numeric" });
const ago = (iso) => {
  if (!iso) return "Belum pernah";
  const m = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (m < 2) return "Baru saja"; if (m < 60) return `${m} menit lalu`;
  const h = Math.round(m / 60); if (h < 24) return `${h} jam lalu`;
  const d = Math.round(h / 24); return d < 31 ? `${d} hari lalu` : new Date(iso).toLocaleDateString("id-ID", { day: "numeric", month: "short", year: "numeric" });
};

export function HistoryTabs({ on }) {
  return (
    <div className="flex gap-1 p-1 rounded-full bg-paper border border-line w-fit">
      {[["/riwayat", "Perubahan data"], ["/aktivitas", "Aktivitas login"]].map(([k, l]) => (
        <a key={k} href={`#${k}`} aria-current={on === k ? "page" : undefined}
          className={`h-9 px-3.5 rounded-full text-[13px] font-bold flex items-center ${on === k ? "bg-bata text-cream" : "text-ink/70"}`}>{l}</a>
      ))}
    </div>
  );
}

export default function Activity() {
  const toast = useToast();
  const [d, setD] = useState(null);
  const [type, setType] = useState("");
  const [by, setBy] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [limit, setLimit] = useState(200);

  useEffect(() => {
    const p = new URLSearchParams({ limit: String(limit) });
    if (type) p.set("type", type); if (by) p.set("by", by); if (from) p.set("date_from", from); if (to) p.set("date_to", to);
    api(`/activity?${p}`).then(setD).catch((e) => toast(e.message, "bad"));
  }, [type, by, from, to, limit]); // eslint-disable-line

  const groups = useMemo(() => {
    const g = [];
    (d?.rows || []).forEach((r) => { if (!g.length || g[g.length - 1].day !== r.tanggal) g.push({ day: r.tanggal, rows: [] }); g[g.length - 1].rows.push(r); });
    return g;
  }, [d]);
  if (!d) return <Loader text="Membuka log aktivitas…" />;

  const exportCsv = () => {
    const esc = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
    const head = ["Tanggal", "Jam (WIB)", "Nama", "Role", "Aktivitas", "Halaman", "Keterangan", "Perangkat"].concat(d.showIp ? ["IP"] : []);
    const lines = [head.join(";")].concat(d.rows.map((r) => [dmy(r.tanggal), r.jam, r.byName, r.role, r.typeLabel, r.pageLabel, r.detail, r.device]
      .concat(d.showIp ? [r.ip] : []).map(esc).join(";")));
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob(["﻿" + lines.join("\n")], { type: "text/csv" }));
    a.download = "log-aktivitas.csv"; a.click();
  };
  const fails = d.rows.filter((r) => r.type === "login_gagal").length;

  return (
    <div className="space-y-4">
      <Title a="Log" b="aktivitas" sub="Siapa login, kapan, dari perangkat apa, dan halaman yang dibuka"
        right={<button className="btn-soft" aria-label="Unduh CSV" onClick={exportCsv} disabled={!d.rows.length}><Download size={16} /><span className="hidden sm:inline">Unduh CSV</span></button>} />
      <HistoryTabs on="/aktivitas" />

      <section className="card p-3">
        <div className="flex items-baseline justify-between gap-2 mb-2">
          <div className="font-extrabold">Per orang</div>
          <div className="text-[12px] text-ink/55">{from || to ? `${from ? dmy(from) : "awal"} – ${to ? dmy(to) : "hari ini"}` : `${d.keepDays} hari terakhir`}</div>
        </div>
        <div className="grid sm:grid-cols-2 lg:grid-cols-3 gap-2">
          {d.people.map((p) => (
            <button key={p.id} onClick={() => setBy(by === p.id ? "" : p.id)} aria-pressed={by === p.id}
              className={`text-left rounded-2xl border p-3 ${by === p.id ? "border-bata bg-blush/60" : "border-line bg-white/55"}`}>
              <div className="flex items-baseline justify-between gap-2">
                <div className="font-bold truncate">{p.name}</div>
                <div className={`text-[12px] shrink-0 ${p.lastSeenAt ? "text-ink/60" : "text-bata font-semibold"}`}>{p.status === "invited" ? "Belum aktivasi" : ago(p.lastSeenAt)}</div>
              </div>
              <div className="text-[11.5px] text-ink/50">{p.role}</div>
              <div className="mt-1.5 text-[12.5px] text-ink/70 num">
                {p.logins} login · aktif {p.activeDays} hari{p.fails ? <span className="text-bata font-bold"> · {p.fails} gagal</span> : null}
              </div>
              {p.topPages.length > 0 && <div className="text-[12px] text-ink/55 truncate">Sering buka: {p.topPages.map((x) => x.page).join(", ")}</div>}
            </button>
          ))}
        </div>
      </section>

      <div className="card p-3 space-y-3">
        <div className="flex gap-1.5 overflow-x-auto -mx-1 px-1 pb-1">
          {[["", "Semua"], ...Object.entries(d.types)].map(([k, l]) => (
            <button key={k} onClick={() => setType(k)} aria-pressed={type === k}
              className={`shrink-0 h-9 px-3.5 rounded-full text-[13px] font-semibold border ${type === k ? "bg-bata text-cream border-bata" : "border-line text-ink/70 bg-paper"}`}>{l}</button>
          ))}
        </div>
        <div className="grid grid-cols-2 gap-2">
          <div><label className="lbl" htmlFor="a-from">Dari tanggal</label><input id="a-from" type="date" className="field" value={from} max={to || undefined} onChange={(e) => setFrom(e.target.value)} /></div>
          <div><label className="lbl" htmlFor="a-to">Sampai tanggal</label><input id="a-to" type="date" className="field" value={to} min={from || undefined} onChange={(e) => setTo(e.target.value)} /></div>
        </div>
        {fails > 0 && type !== "login_gagal" && (
          <button className="text-[13px] font-semibold text-bata" onClick={() => setType("login_gagal")}>{fails} login gagal di daftar ini. Lihat saja yang gagal</button>
        )}
      </div>

      {!groups.length ? <Empty title="Belum ada aktivitas" text={type || by || from || to ? "Tidak ada aktivitas yang cocok dengan filter ini." : "Login, logout, dan halaman yang dibuka akan tercatat di sini."} />
        : groups.map((g) => (
          <section key={g.day}>
            <div className="sticky top-14 z-10 -mx-4 px-4 py-1.5 bg-cream/95 backdrop-blur text-[13px] font-extrabold text-ink/70">{dayKey(g.day)}</div>
            <div className="card divide-y divide-line">
              {g.rows.map((r) => {
                const I = ICON[r.type] || Eye;
                return (
                  <div key={r.id} className="grid grid-cols-[auto_minmax(0,1fr)_auto] gap-3 px-3.5 py-2.5">
                    <div className={`w-9 h-9 rounded-full flex items-center justify-center mt-0.5 ${TONE[r.type] || ""}`}><I size={16} /></div>
                    <div className="min-w-0">
                      <div className="text-[14.5px] leading-snug"><b className="font-extrabold">{r.byName}</b>{" "}
                        <span className="text-ink/75">{r.type === "halaman" ? "membuka" : r.typeLabel.toLowerCase()}</span>
                        {r.pageLabel && <> <b className="font-bold">{r.pageLabel}</b></>}</div>
                      <div className="text-[12px] text-ink/50 mt-0.5 break-words">{[r.role, r.detail, r.device, d.showIp && r.ip].filter(Boolean).join(" · ")}</div>
                    </div>
                    <time className="text-right leading-tight tabular-nums" dateTime={r.at}>
                      <div className="text-[13px] font-bold text-ink/70">{r.jam?.slice(0, 5)}</div>
                    </time>
                  </div>
                );
              })}
            </div>
          </section>
        ))}
      {d.rows.length >= limit && d.total > d.rows.length && <button className="btn-ghost w-full" onClick={() => setLimit(limit + 300)}>Tampilkan lebih lama</button>}
      <p className="text-[12px] text-ink/50">Halaman yang sama oleh orang yang sama dicatat sekali per 30 menit. Log disimpan {d.keepDays} hari.{d.showIp ? "" : " Alamat IP hanya terlihat oleh Marketing Manager."}</p>
    </div>
  );
}
