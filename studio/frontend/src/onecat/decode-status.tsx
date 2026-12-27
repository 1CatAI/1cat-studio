// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useState } from "react";
import { Popover } from "radix-ui";
import { motion } from "motion/react";
import { useQuery, type DecodeAggregate, type Engine } from "./api";
import { format, useText } from "./common";
import { SPRING, SpringNumber, useInterfaceMotion } from "./motion";

const DECODE_RATE_FORMAT = { minimumFractionDigits: 1, maximumFractionDigits: 1 } as const;
const RATE_HOLD_MS = 3500;

export function DecodeStatus() {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const { data: engine } = useQuery<Engine>("/api/inference/status");
  const engineReady = engine?.state === "ready";
  const aggregatePath = engineReady ? "/api/requests/aggregate?window_s=2" : null;
  const { data: aggregate, error } = useQuery<DecodeAggregate>(aggregatePath, 3000);
  const data = error || !engineReady ? undefined : aggregate;
  const activeCount = data?.active_requests ?? 0;
  const rate = data?.decode_tokens_s ?? null;
  const [heldRate, setHeldRate] = useState<number | null>(null);

  useEffect(() => {
    if (!engineReady || (activeCount === 0 && (rate == null || rate <= 0))) {
      setHeldRate(null);
      return;
    }
    if (rate != null && rate > 0) {
      setHeldRate(rate);
      return;
    }
    // While requests are still active, hold the last measured speed briefly across
    // prefill / tool-call transitions instead of flashing to "生成中" on every gap.
    const timer = window.setTimeout(() => setHeldRate(null), RATE_HOLD_MS);
    return () => window.clearTimeout(timer);
  }, [engineReady, activeCount, rate]);

  const displayRate =
    rate != null && rate > 0 ? rate : activeCount > 0 && heldRate != null ? heldRate : rate;
  const live = activeCount > 0 || (displayRate != null && displayRate > 0);
  // Tighten polling to 1s only while requests are actively generating;
  // shared query store coalesces this with the base subscription.
  useQuery<DecodeAggregate>(live ? aggregatePath : null, 1000);
  const label = t("实时聚合 Decode", "Live aggregate Decode");
  const hasRate = displayRate != null && displayRate > 0;
  const buckets = [
    ["dsh", "DeepSeek Harness"],
    ["chat", t("聊天", "Chat")],
    ["api", "API"],
  ] as const;

  return (
    <Popover.Root>
      <Popover.Trigger asChild>
        <motion.button
          type="button"
          whileTap={enabled ? { scale: 0.96 } : undefined}
          transition={enabled ? SPRING.snappy : { duration: 0 }}
          className="oc-header-decode oc-fluid-cloud"
          data-live={live || undefined}
          aria-label={label}
        >
          {live ? (
            <span className="oc-fluid-wave" aria-hidden="true">
              <i />
              <i />
              <i />
            </span>
          ) : (
            <span className="oc-fluid-idle-dot" aria-hidden="true" />
          )}
          <span className="oc-fluid-value">
            {live && !hasRate ? (
              t("生成中", "Streaming")
            ) : displayRate != null ? (
              <SpringNumber
                value={Number(displayRate.toFixed(1))}
                format={DECODE_RATE_FORMAT}
                suffix=" tok/s"
              />
            ) : (
              `${format(displayRate, 1)} tok/s`
            )}
          </span>
          {activeCount > 0 && (
            <span className="oc-fluid-badge">
              {activeCount} {t("并发", "active")}
            </span>
          )}
        </motion.button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          className="oc-decode-popover"
          side="bottom"
          align="end"
          sideOffset={10}
          collisionPadding={12}
          aria-label={label}
        >
          <strong>{label}</strong>
          <p className="oc-muted">
            {t("最近 2 秒 · 所有请求合计", "Last 2 seconds · All requests combined")}
          </p>
          <dl>
            <div>
              <dt>{t("总速率", "Total")}</dt>
              <dd>
                {displayRate != null ? (
                  <SpringNumber
                    value={Number(displayRate.toFixed(1))}
                    format={DECODE_RATE_FORMAT}
                    suffix=" tok/s"
                  />
                ) : (
                  "— tok/s"
                )}
              </dd>
            </div>
            {buckets.map(([key, name]) => (
              <div key={key}>
                <dt>{name}</dt>
                <dd>{format(data?.buckets[key], 1)} tok/s</dd>
              </div>
            ))}
          </dl>
          <p className="oc-decode-requests">
            {data?.active_requests ?? "—"} {t("运行", "running")} ·{" "}
            {data?.waiting_requests ?? "—"} {t("排队", "queued")}
          </p>
          {(error || displayRate == null) && (
            <small className="oc-muted">
              {error
                ? t("暂时无法获取实时数据", "Live data is temporarily unavailable")
                : t("正在采集生成速率", "Measuring generation speed")}
            </small>
          )}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
