// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { Activity, ChevronDown, Cpu, Layers, Thermometer } from "lucide-react";
import { Area, AreaChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { useQuery, type GPU, type DecodeAggregate } from "./api";
import { ErrorNotice, format, useText } from "./common";
import { SPRING, Segments, SpringNumber, useInterfaceMotion } from "./motion";

type Point = {timestamp: number; board_w: Record<string, number | null>};
type Live = { available: boolean; stale: boolean; timestamp?: number; error?: string; gpus: GPU[];
  model_gpu_uuids: string[]; history: Point[] };
export type ModeChange = { at: number; mode: string | null; uuids: string[] };
type Props = { changes: ModeChange[]; devices: {uuid: string; confirmed_mode?: string | null}[];
  pending?: {mode: string | null; uuids: string[]} };

export function LiveGPUs({changes, devices, pending}: Props) {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const {data, error} = useQuery<Live>("/api/gpu/live", 1000);
  const {data: decode, error: decodeError} = useQuery<DecodeAggregate>("/api/requests/aggregate?window_s=2", 1000);
  const [now, setNow] = useState(() => Date.now() / 1000);
  const liveReceipt = useRef<{ data?: Live; at: number }>({ at: 0 });
  if (data && data !== liveReceipt.current.data && data.available && !data.stale && !error) {
    liveReceipt.current = { data, at: Date.now() / 1000 };
  }
  const decodeReceipt = useRef<{ data?: DecodeAggregate; at: number }>({ at: 0 });
  const tpsRing = useRef<Array<{ time: number; tps: number }>>([]);
  if (decode && decode !== decodeReceipt.current.data && !decodeError) {
    const receiptAt = Date.now() / 1000;
    decodeReceipt.current = { data: decode, at: receiptAt };
    const sampleTps =
      decode.decode_tokens_s != null && decode.active_requests > 0
        ? decode.decode_tokens_s
        : 0;
    const sampleTime = data?.timestamp || receiptAt;
    const prev = tpsRing.current;
    if (!prev.length || sampleTime - prev[prev.length - 1].time >= 0.8) {
      tpsRing.current = [
        ...prev.filter((item) => sampleTime - item.time <= 130),
        { time: sampleTime, tps: sampleTps },
      ];
    }
  }
  const [selected, setSelected] = useState<string>();
  const [chartMode, setChartMode] = useState<"power" | "speed" | "both">("power");
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(timer);
  }, []);
  const gpus = data?.gpus || [];
  const assigned = data?.model_gpu_uuids || [];
  const main = assigned.length ? gpus.filter(g => assigned.includes(g.uuid)) : gpus;
  const other = assigned.length ? gpus.filter(g => !assigned.includes(g.uuid)) : [];
  const focus = gpus.find(g => g.uuid === selected);
  const ids = focus ? [focus.uuid] : assigned.length ? assigned : main.map(g => g.uuid);
  // Compare against client receipt time rather than server wall clock so clock
  // skew or brief public-tunnel jitter does not blink live telemetry off.
  const fresh = !!data?.available && !data.stale && liveReceipt.current.at > 0 && now - liveReceipt.current.at < 6;
  const rateFresh = !!decode && decodeReceipt.current.at > 0 && now - decodeReceipt.current.at < 8;
  function sum(values: (number | undefined | null)[]) {
    return values.length && values.every((v): v is number => v != null) ? values.reduce((a,b) => a+b, 0) : null;
  }
  const allBoards = !assigned.length && !focus;
  const readings = ids.map(id => gpus.find(g => g.uuid === id)?.power_w);
  const reporting = readings.filter((w): w is number => w != null);
  const power = fresh ? sum(allBoards ? reporting : readings) : null;
  const limit = sum(ids.map(id => gpus.find(g => g.uuid === id)?.power_limit_w));
  const tpsSamples = tpsRing.current;
  const points = (data?.history || []).map(p => {
    const samples = ids.map(id => p.board_w?.[id]);
    let matchedTps: number | null = null;
    for (let i = tpsSamples.length - 1; i >= 0; i--) {
      if (Math.abs(tpsSamples[i].time - p.timestamp) <= 2.2) {
        matchedTps = tpsSamples[i].tps;
        break;
      }
    }
    return {
      time: p.timestamp,
      watts: sum(allBoards ? samples.filter(w => w != null) : samples),
      tps: matchedTps,
    };
  });
  const liveTps =
    rateFresh && decode?.decode_tokens_s != null && decode.active_requests > 0
      ? decode.decode_tokens_s
      : null;
  const efficiencyTokPerJ =
    liveTps != null && power != null && power > 1 ? liveTps / power : null;
  const end = data?.timestamp || now;
  const plot = useRef<HTMLDivElement>(null);
  const previous = useRef(end);
  useLayoutEffect(() => {
    const elapsed = end - previous.current;
    previous.current = end;
    const node = plot.current;
    if (!node || !fresh || elapsed <= 0 || elapsed > 3 || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const width = node.querySelector(".recharts-cartesian-grid")?.getBoundingClientRect().width || 0;
    const offset = width * elapsed / 120;
    const animations = Array.from(node.querySelectorAll(".recharts-area, .recharts-reference-line")).map(el =>
      el.animate([{transform: `translateX(${offset}px)`}, {transform: "translateX(0)"}],
        {duration: Math.min(1000, elapsed * 1000), easing: "linear"}));
    return () => animations.forEach(a => a.cancel());
  }, [end, fresh]);
  function modeName(id?: string | null) {
    if (id === "eco") return t("省电", "Eco");
    if (id === "balanced") return t("均衡", "Balanced");
    if (id === "performance") return t("性能", "Performance");
    return t("手动", "Manual");
  }
  const markers = changes.filter(c => c.at >= end - 120 && c.at <= end && c.uuids.some(id => ids.includes(id)));
  const scopeLabel = focus ? "GPU " + focus.index : assigned.length ? t("推理卡总功率", "Inference board power") : reporting.length < ids.length ? t("已测 GPU 功率", "Measured GPU power") : t("全部 GPU 总功率", "All GPU power");
  function board(g: GPU) {
    const open = focus?.uuid === g.uuid;
    const confirmed = devices.find(d => d.uuid === g.uuid)?.confirmed_mode;
    const verifying = pending?.uuids.includes(g.uuid);
    const memory = fresh && g.memory_used_mib != null && g.memory_total_mib ? g.memory_used_mib / g.memory_total_mib : null;
    return <article key={g.uuid} className={'perf-board' + (open ? ' selected' : '')}>
      <button type="button" className="perf-board-toggle" aria-expanded={open} onClick={() => setSelected(open ? undefined : g.uuid)}>
        <span className="perf-slot"><Cpu size={16}/>GPU {g.index}</span>
        <span className="perf-board-name"><b>{g.name.replace(/^Tesla /,"")}</b>
          <small>{verifying ? (pending?.mode && confirmed === pending.mode ? t("读数已确认","Readback confirmed") : t("等待确认","Awaiting confirmation")) : confirmed ? modeName(confirmed) : t("设备读数","Device readings")}</small>
        </span>
        <span className="perf-row-w">
          {fresh && g.power_w != null ? <SpringNumber value={Math.round(g.power_w)} /> : "—"} <small>W</small>
        </span>
        <span className="perf-temp">
          <Thermometer size={14}/>
          {fresh && g.temperature_c != null ? <SpringNumber value={Math.round(g.temperature_c)} suffix=" °C" /> : "— °C"}
        </span>
        <span className="perf-memory">
          <small>
            {t("显存","VRAM")}{" "}
            {memory != null ? <SpringNumber value={Math.round(memory * 100)} suffix="%" /> : "—%"}
          </small>
          <span className="perf-track">
            <i style={{ transform: `scaleX(${memory == null ? 0 : Math.max(0, Math.min(1, memory))})` }} />
          </span>
        </span>
        <ChevronDown size={16} className="perf-disclose"/>
      </button>
      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            key="detail"
            initial={enabled ? { opacity: 0, height: 0 } : false}
            animate={{ opacity: 1, height: "auto" }}
            exit={enabled ? { opacity: 0, height: 0 } : undefined}
            transition={enabled ? SPRING.fluid : { duration: 0 }}
            style={{ overflow: "hidden" }}
          >
            <div className="perf-board-detail">
              <span>{t("显存","VRAM")} <b>{format(fresh && g.memory_used_mib != null ? g.memory_used_mib/1024 : null, 1)} / {format(g.memory_total_mib == null ? null : g.memory_total_mib/1024, 0)} GiB</b></span>
              <span>{t("利用率","Utilization")} <b>{format(fresh ? g.utilization : null,0)}%</b></span>
              <span>{t("核心频率","Clock")} <b>{format(fresh ? g.graphics_clock_mhz : null,0)} MHz</b></span>
              <span>{t("功率上限","Power limit")} <b>{format(fresh ? g.power_limit_w : null,0)} W</b></span>
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </article>;
  }
  return <>
    <section className="perf-signal" aria-label={t("实时 GPU 监测","Live GPU telemetry")}>
      <header>
        <h2><Activity size={18}/>{t("实时功率与能效","Live power & throughput")}</h2>
        <div className="perf-signal-tools">
          <Segments className="perf-chart-seg" role="radiogroup" aria-label={t("曲线视图", "Chart view")}>
            {([
              ["power", t("功率", "Power")],
              ["speed", t("速度", "Speed")],
              ["both", t("联动", "Synced")],
            ] as const).map(([mode, label]) => (
              <button
                key={mode}
                type="button"
                role="radio"
                aria-checked={chartMode === mode}
                onClick={() => setChartMode(mode)}
              >
                {label}
              </button>
            ))}
          </Segments>
          <span className={'perf-fresh'+(fresh?' online':'')}><i/>{fresh?t("实时采样","Live"):data?t("采样已暂停","Paused"):t("等待读数","Awaiting data")}</span>
        </div>
      </header>
      <div className="perf-signal-body">
        <div className="perf-metrics">
          <span>{scopeLabel}</span>
          <strong data-testid="live-power">
            {power != null ? <SpringNumber value={Math.round(power)} /> : "—"}
            <small> W</small>
          </strong>
          <div className="perf-limit">{t("功率上限","Power limit")} {format(fresh ? limit : null,0)} W</div>
          {fresh && reporting.length < ids.length && <div className="perf-limit" data-testid="power-coverage">{t("功率读数","Power readings")} {reporting.length}/{ids.length} GPU</div>}
          <div className="perf-decode">
            <span>{t("整机生成速度","Total decode rate")}</span>
            {liveTps != null ? (
              <b>
                <SpringNumber
                  value={Number(liveTps.toFixed(1))}
                  format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
                />{" "}
                <small>tok/s</small>
              </b>
            ) : <b>{rateFresh && decode?.active_requests === 0 ? t("等待请求","Idle") : t("等待读数","Awaiting data")}</b>}
            {efficiencyTokPerJ != null && (
              <span className="perf-efficiency">
                {t("实时能效比", "Efficiency")}{" "}
                <b>
                  <SpringNumber
                    value={Number(efficiencyTokPerJ.toFixed(2))}
                    format={{ minimumFractionDigits: 2, maximumFractionDigits: 2 }}
                    suffix=" tok/J"
                  />
                </b>
              </span>
            )}
          </div>
        </div>
        <div className="perf-plot" ref={plot}>
          <ResponsiveContainer width="100%" height={198} minWidth={0}>
            <AreaChart data={points} margin={{top:22,right:chartMode === "both" ? 6 : 12,bottom:0,left:0}}>
              <defs>
                <linearGradient id="perf-fill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor="#32d74b" stopOpacity={0.32}/><stop offset="100%" stopColor="#32d74b" stopOpacity={0.02}/></linearGradient>
                <linearGradient id="perf-tps-fill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor="#ff6b42" stopOpacity={0.34}/><stop offset="100%" stopColor="#ff6b42" stopOpacity={0.02}/></linearGradient>
              </defs>
              <CartesianGrid stroke="#ffffff18" strokeDasharray="3 6" vertical={false}/>
              <XAxis dataKey="time" type="number" domain={[end-120,end]} allowDataOverflow tickLine={false} axisLine={false} tick={{fontSize:10,fill:"#a1a1aa"}} tickFormatter={v=>new Date(v*1000).toLocaleTimeString([], {minute:"2-digit",second:"2-digit"})} minTickGap={32}/>
              {(chartMode === "power" || chartMode === "both") && (
                <YAxis yAxisId="power" domain={[0,(max:number)=>Math.max(50,Math.ceil(Math.max(max,limit || 0)/50)*50)]} tick={{fontSize:10,fill:"#a1a1aa"}} tickLine={false} axisLine={false} width={38}/>
              )}
              {(chartMode === "speed" || chartMode === "both") && (
                <YAxis yAxisId="tps" orientation={chartMode === "both" ? "right" : "left"} domain={[0,(max:number)=>Math.max(40,Math.ceil((max || 0)/20)*20)]} tick={{fontSize:10,fill:"#ff9b7e"}} tickLine={false} axisLine={false} width={38}/>
              )}
              <Tooltip
                contentStyle={{background:"#151519", border:"1px solid rgba(255,255,255,0.12)", borderRadius:12,color:"#fff",fontSize:12}}
                labelFormatter={v=>new Date(Number(v)*1000).toLocaleTimeString()}
                formatter={(v, name)=> name === "tps" ? [format(Number(v),1)+" tok/s", t("生成速度", "Decode rate")] : [format(Number(v),1)+" W", scopeLabel]}
              />
              {(chartMode === "power" || chartMode === "both") && (
                <Area yAxisId="power" dataKey="watts" stroke="#32d74b" fill="url(#perf-fill)" strokeWidth={2.2} type="linear" connectNulls={false} isAnimationActive={false}/>
              )}
              {(chartMode === "speed" || chartMode === "both") && (
                <Area yAxisId="tps" dataKey="tps" stroke="#ff6b42" fill="url(#perf-tps-fill)" strokeWidth={2.2} type="monotone" connectNulls isAnimationActive={false}/>
              )}
              {markers.map((m,i)=><ReferenceLine key={m.at} yAxisId={chartMode === "speed" ? "tps" : "power"} x={m.at} stroke="#ff9f0a" strokeDasharray="4 4" label={i===0?{value:modeName(m.mode),position:"insideTop",fill:"#ffd60a",fontSize:11}:undefined}/>)}
            </AreaChart>
          </ResponsiveContainer>
          <footer>
            <span className="perf-legend-items">
              {(chartMode === "power" || chartMode === "both") && <span><i/>{scopeLabel}</span>}
              {(chartMode === "speed" || chartMode === "both") && <span><i className="tps"/>{t("生成速度 (tok/s)", "Decode (tok/s)")}</span>}
            </span>
            <span>{t("最近 2 分钟","Last 2 minutes")}</span>
          </footer>
        </div>
      </div>
      {focus && <button className="perf-reset" onClick={()=>setSelected(undefined)}>{t("返回总览","Back to overview")}</button>}
    </section>
    <ErrorNotice error={error || data?.error}/>
    <section className="perf-rack">
      <header><h2><Layers size={18}/>{assigned.length ? t("推理显卡","Inference GPUs") : t("显卡","GPUs")}</h2><small>{main.length} GPU</small></header>
      {main.map(board)}
      {!main.length && <p>{t("等待 GPU 设备数据","Waiting for GPU inventory")}</p>}
      {other.length > 0 && <details onToggle={e=>{if(!e.currentTarget.open && other.some(g=>g.uuid===selected)) setSelected(undefined);}}>
        <summary>{t("其他设备","Other devices")} ({other.length})</summary>{other.map(board)}
      </details>}
    </section>
  </>;
}
