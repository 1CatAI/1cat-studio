// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import {
	Children,
	cloneElement,
	isValidElement,
	createContext,
	useContext,
	useEffect,
	useId,
	useLayoutEffect,
	useSyncExternalStore,
	type ReactNode,
	type ComponentProps,
} from "react";
import { MotionConfig, motion, type Transition } from "motion/react";
import NumberFlow, { type Format } from "@number-flow/react";

/**
 * Calibrated physical spring presets inspired by iOS Fluid Interfaces & ColorOS 17 Luminous Engine.
 * All springs are velocity-aware and interruptible mid-flight.
 */
export const SPRING = {
	snappy: { type: "spring", stiffness: 520, damping: 34, mass: 0.8 } as const satisfies Transition,
	fluid: { type: "spring", stiffness: 360, damping: 30, mass: 0.9 } as const satisfies Transition,
	sheet: { type: "spring", stiffness: 310, damping: 32, mass: 0.95 } as const satisfies Transition,
	gentle: { type: "spring", stiffness: 230, damping: 28, mass: 1.0 } as const satisfies Transition,
};

export const MOTION = {
	compact: 0.18,
	state: 0.24,
	panel: 0.3,
	ease: [0.22, 1, 0.36, 1] as const,
};

const Context = createContext({ enabled: true });
export const useInterfaceMotion = () => useContext(Context);
const reducedQuery = "(prefers-reduced-motion: reduce)";
const subscribeReduced = (listener: () => void) => {
	const media = matchMedia(reducedQuery);
	media.addEventListener("change", listener);
	return () => media.removeEventListener("change", listener);
};

export function InterfaceMotion({ children }: { children: ReactNode }) {
	const reduced = useSyncExternalStore(
		subscribeReduced,
		() => matchMedia(reducedQuery).matches,
	);
	const enabled = !reduced;
	useLayoutEffect(() => {
		document.documentElement.dataset.uiMotion = enabled ? "on" : "off";
	}, [enabled]);
	useEffect(() => {
		if (!enabled) return;
		// Animate only explicit disclosure operations, never append/stream/resize events.
		const running = new Map<
			HTMLDetailsElement,
			{ animation?: Animation; target: boolean; frame?: number }
		>();
		const finish = (details: HTMLDetailsElement, target: boolean) => {
			details.open = target;
			details.style.removeProperty("height");
			details.style.removeProperty("overflow");
			delete details.dataset.expanding;
			running.delete(details);
		};
		const click = (event: MouseEvent) => {
			const target = event.target as Element;
			const summary = target.closest("summary");
			const details = summary?.parentElement;
			if (
				!(details instanceof HTMLDetailsElement) ||
				!details.closest(".oc-workspace, .oc-dialog") ||
				target.closest("a,button,input,select") ||
				event.defaultPrevented
			)
				return;
			event.preventDefault();
			const previous = running.get(details);
			const opening = previous ? !previous.target : !details.open;
			const from = details.getBoundingClientRect().height;
			previous?.animation?.cancel();
			if (previous?.frame) cancelAnimationFrame(previous.frame);
			const state: { animation?: Animation; target: boolean; frame?: number } =
				{ target: opening };
			running.set(details, state);
			details.dataset.expanding = String(opening);
			details.style.height = `${from}px`;
			details.style.overflow = "clip";
			details.open = true;
			// The native toggle also mounts lazy reasoning content through React.
			state.frame = requestAnimationFrame(() => {
				state.frame = requestAnimationFrame(() => {
					if (!details.isConnected) {
						finish(details, opening);
						return;
					}
					details.style.height = "auto";
					if (!opening) details.open = false;
					const to = details.getBoundingClientRect().height;
					details.open = true;
					details.style.height = `${from}px`;
					state.animation = details.animate(
						[{ height: `${from}px` }, { height: `${to}px` }],
						{ duration: 260, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
					);
					state.animation.onfinish = () => finish(details, opening);
				});
			});
		};
		document.addEventListener("click", click);
		return () => {
			document.removeEventListener("click", click);
			running.forEach((state, details) => {
				state.animation?.cancel();
				if (state.frame) cancelAnimationFrame(state.frame);
				finish(details, state.target);
			});
		};
	}, [enabled]);
	return (
		<Context.Provider value={{ enabled }}>
			<MotionConfig
				reducedMotion={enabled ? "user" : "always"}
				transition={enabled ? SPRING.fluid : { duration: 0 }}
			>
				{children}
			</MotionConfig>
		</Context.Provider>
	);
}

const SPRING_TRANSFORM_TIMING = { duration: 420, easing: "cubic-bezier(0.22, 1, 0.36, 1)" } as const;
const SPRING_SPIN_TIMING = { duration: 420, easing: "cubic-bezier(0.22, 1, 0.36, 1)" } as const;
const SPRING_OPACITY_TIMING = { duration: 220, easing: "ease-out" } as const;

const subscribeVisibility = (listener: () => void) => {
	if (typeof document === "undefined") return () => {};
	document.addEventListener("visibilitychange", listener);
	return () => document.removeEventListener("visibilitychange", listener);
};
const getDocumentVisible = () => typeof document === "undefined" || !document.hidden;

/** Smooth iOS/ColorOS vertical rolling numeric counter backed by @number-flow/react. */
export function SpringNumber({
	value,
	format,
	prefix,
	suffix,
	className,
}: {
	value: number;
	format?: Format;
	prefix?: string;
	suffix?: string;
	className?: string;
}) {
	const { enabled } = useInterfaceMotion();
	const visible = useSyncExternalStore(subscribeVisibility, getDocumentVisible);
	return (
		<NumberFlow
			value={Number.isFinite(value) ? value : 0}
			format={format}
			prefix={prefix}
			suffix={suffix}
			className={className}
			animated={enabled && visible}
			respectMotionPreference
			transformTiming={SPRING_TRANSFORM_TIMING}
			spinTiming={SPRING_SPIN_TIMING}
			opacityTiming={SPRING_OPACITY_TIMING}
		/>
	);
}

/** Only a semantic phase change animates; live numeric updates keep their DOM and position. */
export function Phase({
	phase,
	children,
	className = "",
}: { phase: string; children: ReactNode; className?: string }) {
	const { enabled } = useInterfaceMotion();
	return (
		<motion.span
			key={phase}
			className={`oc-phase ${className}`}
			initial={enabled ? { opacity: 0, y: 3 } : false}
			animate={{ opacity: 1, y: 0 }}
			transition={enabled ? SPRING.snappy : { duration: 0 }}
		>
			{children}
		</motion.span>
	);
}

/** A moving spring selection background; the controls themselves never move or remount. */
export function Segments({
	children,
	className = "",
	...props
}: ComponentProps<"div">) {
	const id = useId();
	const { enabled } = useInterfaceMotion();
	return (
		<div {...props} className={`oc-segments oc-motion-segments ${className}`}>
			{Children.map(children, (child) => {
				if (!isValidElement<ComponentProps<"button">>(child)) return child;
				const selected =
					child.props["aria-pressed"] || child.props["aria-checked"] || child.props["aria-selected"];
				return cloneElement(
					child,
					{},
					<>
						{selected && (
							<motion.span
								layoutId={`segment-${id}`}
								className="oc-segment-highlight"
								transition={enabled ? SPRING.fluid : { duration: 0 }}
							/>
						)}
						<span className="oc-segment-label">{child.props.children}</span>
					</>,
				);
			})}
		</div>
	);
}
