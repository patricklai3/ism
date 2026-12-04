/**
 * Unified Customer Portal — Mountable 5-Step Self-Serve Booking Component (vanilla ES module).
 * Strictly DOM-safe: builds all nodes via createElement + textContent (zero HTML string injection
 * and zero browser storage usage).
 */

import {
	BookingApiError,
	confirmSelfServeBooking,
	fetchBookingConfig,
	fetchPackages,
	fetchSlots,
	optOutBookingPinToDrive,
	requestBookingOtp,
	submitBookingPinToDrive,
} from "./booking_api.js";
import { createBookingStore } from "./booking_state.js";

const STEP_LABELS = [
	{ step: 1, label: "Vehicle" },
	{ step: 2, label: "Services" },
	{ step: 3, label: "Time" },
	{ step: 4, label: "Details" },
	{ step: 5, label: "Confirmed" },
];

const VEHICLE_COLOR_PRESETS = [
	"Pearl White",
	"Solid Black",
	"Stealth Grey",
	"Midnight Silver",
	"Deep Blue",
	"Ultra Red",
	"Quicksilver",
];

function el(tag, attrs = null, ...children) {
	const node = document.createElement(tag);
	if (attrs) {
		for (const [key, value] of Object.entries(attrs)) {
			if (value === undefined || value === null || value === false) continue;
			if (key === "className") {
				node.className = value;
			} else if (key === "textContent") {
				node.textContent = String(value);
			} else if (key === "value") {
				node.value = String(value);
			} else if (key === "disabled") {
				node.disabled = Boolean(value);
			} else if (key === "required") {
				node.required = Boolean(value);
			} else if (key.startsWith("on") && typeof value === "function") {
				node.addEventListener(key.slice(2).toLowerCase(), value);
			} else {
				node.setAttribute(key, value === true ? "" : String(value));
			}
		}
	}
	for (const child of children) {
		if (child === undefined || child === null || child === false) continue;
		if (Array.isArray(child)) {
			for (const nested of child) {
				if (nested !== undefined && nested !== null && nested !== false) {
					node.append(typeof nested === "string" ? document.createTextNode(nested) : nested);
				}
			}
		} else {
			node.append(typeof child === "string" ? document.createTextNode(child) : child);
		}
	}
	return node;
}

function formatDatePillLabel(isoDate) {
	if (!isoDate || typeof isoDate !== "string") return { top: "", bottom: "" };
	const parts = isoDate.split("-").map(Number);
	if (parts.length !== 3 || parts.some(Number.isNaN)) {
		return { top: isoDate, bottom: "" };
	}
	const dt = new Date(parts[0], parts[1] - 1, parts[2]);
	const weekday = dt.toLocaleDateString(undefined, { weekday: "short" });
	const monthDay = dt.toLocaleDateString(undefined, { month: "short", day: "numeric" });
	return { top: weekday, bottom: monthDay };
}

function formatFullDateLabel(isoDate) {
	if (!isoDate || typeof isoDate !== "string") return "";
	const parts = isoDate.split("-").map(Number);
	if (parts.length !== 3 || parts.some(Number.isNaN)) return isoDate;
	const dt = new Date(parts[0], parts[1] - 1, parts[2]);
	return dt.toLocaleDateString(undefined, {
		weekday: "short",
		month: "short",
		day: "numeric",
		year: "numeric",
	});
}

function renderUnavailableCard(container, { bookingBoot, portalEnabled, onOpenVisits }) {
	const shop = (bookingBoot && bookingBoot.shop) || {};
	const reason =
		(bookingBoot && bookingBoot.disabled_reason) ||
		"Online self-serve booking is currently unavailable. Please call our shop and we will gladly schedule your visit.";
	const card = el(
		"section",
		{ className: "ism-card", "aria-labelledby": "ism-booking-unavailable-title" },
		el("h2", {
			id: "ism-booking-unavailable-title",
			className: "ism-card__title",
			textContent: "Online Booking Unavailable",
		}),
		el("p", { className: "ism-card__text", textContent: reason }),
		el(
			"div",
			{ className: "ism-contact-actions" },
			shop.phone
				? el("a", {
						className: "ism-btn ism-btn-primary",
						href: `tel:${String(shop.phone).replace(/\s+/g, "")}`,
						textContent: `Call ${shop.phone}`,
					})
				: null,
			portalEnabled !== false && typeof onOpenVisits === "function"
				? el("button", {
						type: "button",
						className: "ism-btn ism-btn-secondary",
						onClick: () => onOpenVisits(),
						textContent: "View My Visits",
					})
				: null
		)
	);
	container.replaceChildren(card);
}

export function mountBookingFlow(
	container,
	{
		bookingBoot = null,
		prefill = null,
		isAuthenticated = false,
		portalEnabled = true,
		onBookingConfirmed = null,
		onOpenVisits = null,
		onRefreshNonce = null,
		notify = null,
	} = {}
) {
	if (!container) {
		return {
			destroy() {},
			updatePrefill() {},
		};
	}

	let activeBoot = bookingBoot && typeof bookingBoot === "object" ? { ...bookingBoot } : {};
	let destroyed = false;

	if (!activeBoot.enabled) {
		renderUnavailableCard(container, { bookingBoot: activeBoot, portalEnabled, onOpenVisits });
		return {
			destroy() {
				destroyed = true;
				container.replaceChildren();
			},
			updatePrefill() {},
		};
	}

	const policy = activeBoot.policy || {};
	const shop = activeBoot.shop || {};
	const isDemoMode = Boolean(activeBoot.demo_mode);
	const maxPackages = Math.max(1, Number(policy.max_packages_per_booking) || 5);
	const store = createBookingStore(activeBoot);

	let resendTimerId = null;
	let pendingFocusId = null;
	let step1Attempted = false;

	// Build mount structure inside container
	const hpFieldName = activeBoot.honeypot_field || "website_url";
	const hpInput = el("input", {
		id: "ism-hp-website",
		name: hpFieldName,
		type: "text",
		tabindex: "-1",
		autocomplete: "off",
		"aria-hidden": "true",
		className: "ism-hp-field",
	});

	const stepperList = el(
		"ol",
		{ className: "ism-stepper__list" },
		STEP_LABELS.map((item) =>
			el(
				"li",
				{ className: "ism-stepper__item", "data-step": String(item.step) },
				el("span", { className: "ism-stepper__num", textContent: String(item.step) }),
				el("span", { className: "ism-stepper__label", textContent: item.label })
			)
		)
	);
	const stepperEl = el(
		"nav",
		{ id: "ism-booking-stepper", className: "ism-stepper", "aria-label": "Booking steps" },
		stepperList
	);
	const statusEl = el("div", {
		id: "ism-booking-status",
		className: "ism-live-region",
		"aria-live": "polite",
	});
	const stepMountEl = el("div", { id: "ism-booking-app", className: "ism-booking-flow" });

	const wrapper = el(
		"div",
		{ className: "ism-booking-root" },
		hpInput,
		isDemoMode
			? el(
					"div",
					{ className: "ism-demo-banner", role: "status" },
					el("strong", { textContent: "Demo Mode Active" }),
					" — SMS verification is bypassed for testing."
				)
			: null,
		stepperEl,
		statusEl,
		stepMountEl
	);
	container.replaceChildren(wrapper);

	function stopResendTimer() {
		if (resendTimerId !== null) {
			window.clearInterval(resendTimerId);
			resendTimerId = null;
		}
	}

	function startResendTimer() {
		stopResendTimer();
		if (store.getState().otp.resend_seconds_left <= 0) return;
		resendTimerId = window.setInterval(() => {
			if (destroyed) {
				stopResendTimer();
				return;
			}
			store.tickResendCountdown();
			if (store.getState().otp.resend_seconds_left <= 0) {
				stopResendTimer();
			}
		}, 1000);
	}

	function readHoneypotValue() {
		return hpInput && "value" in hpInput ? String(hpInput.value || "") : "";
	}

	function selectedPackagesList(state) {
		const byId = new Map(state.packagesCatalog.map((pkg) => [pkg.package_id, pkg]));
		return state.selectedPackageIds.map((id) => byId.get(id)).filter(Boolean);
	}

	function matchingGenerationsForVehicle(model, year) {
		const map = (activeBoot && activeBoot.vehicle_generations) || {};
		const list = model && Array.isArray(map[model]) ? map[model] : [];
		if (!list.length) return [];
		if (!year) return list;
		return list.filter((entry) => {
			const yf = entry.year_from ? Number(entry.year_from) : null;
			const yt = entry.year_to ? Number(entry.year_to) : null;
			if (yf && year < yf) return false;
			if (yt && year > yt) return false;
			return true;
		});
	}

	function vehicleSummaryText(vehicleObj) {
		if (window.ISMVehicleDisplay) {
			return window.ISMVehicleDisplay.formatText(vehicleObj, { fallback: "" });
		}
		const parts = [];
		const yr = vehicleObj && (vehicleObj.year || vehicleObj.model_year);
		if (yr) parts.push(String(yr));
		if (vehicleObj && vehicleObj.color) parts.push(String(vehicleObj.color).trim());
		if (vehicleObj && vehicleObj.model) parts.push(String(vehicleObj.model));
		const core = parts.join(" ");
		const plate = String((vehicleObj && vehicleObj.license_plate) || "").trim();
		return core && plate ? `${core} (${plate})` : core || plate;
	}

	function renderVehicleDisplayNode(vehicleObj, { showVin = false, extraClass = "ism-veh--responsive-tight" } = {}) {
		const norm = window.ISMVehicleDisplay
			? window.ISMVehicleDisplay.normalize(vehicleObj)
			: {
					year: vehicleObj && (vehicleObj.year || vehicleObj.model_year)
						? String(vehicleObj.year || vehicleObj.model_year)
						: "",
					color: (vehicleObj && vehicleObj.color) || "",
					model: (vehicleObj && vehicleObj.model) || "",
					manufacturer: (vehicleObj && vehicleObj.manufacturer) || "",
					plate: (vehicleObj && (vehicleObj.license_plate || vehicleObj.plate)) || "",
					vin: (vehicleObj && vehicleObj.vin) || "",
					display: typeof vehicleObj === "string" ? vehicleObj : (vehicleObj && vehicleObj.display) || "",
				};
		const tooltip = window.ISMVehicleDisplay
			? window.ISMVehicleDisplay.formatTooltip(norm)
			: vehicleSummaryText(norm);
		const modelPart = norm.model || norm.manufacturer;
		const children = [];
		if (norm.year) children.push(el("span", { className: "ism-veh__year", textContent: norm.year }));
		if (norm.color) children.push(el("span", { className: "ism-veh__color", textContent: norm.color }));
		if (modelPart) children.push(el("span", { className: "ism-veh__model", textContent: modelPart }));
		if (norm.plate) children.push(el("span", { className: "ism-veh__plate", textContent: norm.plate }));
		if (showVin && norm.vin) {
			children.push(el("span", { className: "ism-veh__vin", textContent: `VIN: ${norm.vin}` }));
		}
		if (!children.length) {
			const fb = norm.display || norm.vin || "Vehicle";
			children.push(el("span", { className: "ism-veh__fallback", textContent: fb }));
		}
		return el(
			"span",
			{
				className: `ism-veh${extraClass ? ` ${extraClass}` : ""}`,
				title: tooltip || undefined,
			},
			children
		);
	}

	function renderVehicleSummaryPill(state) {
		return el(
			"span",
			{ className: "ism-summary-pill ism-summary-pill--vehicle" },
			renderVehicleDisplayNode(state.vehicle)
		);
	}

	function canProceedStep1(state) {
		return Boolean(state.vehicle.model && state.vehicle.color && state.vehicle.color.trim());
	}

	async function refreshFormNonce() {
		try {
			const nextCfg =
				typeof onRefreshNonce === "function" ? await onRefreshNonce() : await fetchBookingConfig();
			if (nextCfg && typeof nextCfg === "object") {
				activeBoot = { ...activeBoot, ...nextCfg };
				return true;
			}
		} catch {
			// Fall through to caller message
		}
		return false;
	}

	async function loadPackagesForVehicle() {
		const state = store.getState();
		if (state.loading.packages) return;
		step1Attempted = true;
		if (!state.vehicle.model) {
			store.setError(
				state.vehicleMode === "saved" && state.savedVehicles.length > 0
					? "Please select one of your saved vehicles or choose to book for a different vehicle."
					: "Please select your vehicle model to continue."
			);
			return;
		}
		if (!state.vehicle.color || !state.vehicle.color.trim()) {
			pendingFocusId = "ism-vehicle-color";
			store.setError("Please select or enter your vehicle color to continue.");
			return;
		}
		store.clearError();
		store.setLoading("packages", true);
		try {
			const res = await fetchPackages({
				vehicle_model: state.vehicle.model,
				vehicle_year: state.vehicle.year,
				vehicle_generation: state.vehicle.generation || undefined,
			});
			if (destroyed) return;
			store.setPackagesCatalog(res.packages || []);
			store.setStep(2);
		} catch (err) {
			if (!destroyed) handleApiError(err);
		} finally {
			if (!destroyed) store.setLoading("packages", false);
		}
	}

	async function loadSlots({ append = false, preserveError = false } = {}) {
		const state = store.getState();
		const loadingKey = append ? "moreSlots" : "slots";
		if (state.loading[loadingKey]) return;
		if (state.selectedPackageIds.length === 0) {
			store.setError("Please select at least one service to continue.");
			return;
		}
		if (!preserveError) {
			store.clearError();
		}
		store.setLoading(loadingKey, true);
		try {
			const res = await fetchSlots({
				package_ids: state.selectedPackageIds,
				start_date: append ? state.slotsWindow.nextStartDate : undefined,
				days_ahead: 14,
				vehicle_model: state.vehicle.model,
				vehicle_year: state.vehicle.year,
				vehicle_generation: state.vehicle.generation || undefined,
			});
			if (destroyed) return;
			store.setSlotsResult(res, { append });
			if (!append) {
				store.setStep(3, { preserveError });
			}
		} catch (err) {
			if (!destroyed) handleApiError(err);
		} finally {
			if (!destroyed) store.setLoading(loadingKey, false);
		}
	}

	function buildBookingRequestPayload(state) {
		const color = (state.vehicle.color || "").trim();
		const licensePlate = (state.vehicle.license_plate || "").trim().toUpperCase();
		const vin = (state.vehicle.vin || "").trim().toUpperCase();
		return {
			package_ids: state.selectedPackageIds,
			target_date: state.selectedSlot ? state.selectedSlot.date : "",
			customer_arrival_time: state.selectedSlot ? state.selectedSlot.customer_arrival_time : "",
			customer_name: state.customer.customer_name.trim(),
			phone: state.customer.phone.trim(),
			email: state.customer.email.trim() || undefined,
			vehicle_id:
				state.vehicleMode === "saved" && state.vehicle.vehicle_id
					? state.vehicle.vehicle_id
					: undefined,
			vehicle_model: state.vehicle.model || undefined,
			vehicle_year: state.vehicle.year || undefined,
			vehicle_color: color || undefined,
			license_plate: licensePlate || undefined,
			vin: vin || undefined,
			vehicle_generation: state.vehicle.generation || undefined,
			vin_or_plate: vin || licensePlate || undefined,
			notes: state.customer.notes.trim() || undefined,
			waiter_preference: policy.enable_waiter_preference
				? state.customer.waiter_preference
				: undefined,
			website_url: readHoneypotValue(),
			form_nonce: activeBoot.form_nonce || undefined,
		};
	}

	function validateCustomerDetails(state) {
		if (!state.customer.customer_name.trim()) {
			store.setError("Please enter your full name.");
			return false;
		}
		if (!state.customer.phone.trim()) {
			store.setError("Please enter your mobile phone number.");
			return false;
		}
		if (policy.require_email && !state.customer.email.trim()) {
			store.setError("Please enter your email address.");
			return false;
		}
		return true;
	}

	async function handleSendOtp() {
		const state = store.getState();
		if (state.loading.otp) return;
		if (!validateCustomerDetails(state)) return;
		if (!state.selectedSlot) {
			store.setError("Please choose a drop-off time first.");
			return;
		}
		store.clearError();
		store.setLoading("otp", true);
		try {
			const res = await requestBookingOtp(buildBookingRequestPayload(state));
			if (destroyed) return;
			store.setOtpRequested(res);
			startResendTimer();
			pendingFocusId = "ism-otp-code-input";
			render(store.getState());
		} catch (err) {
			if (destroyed) return;
			if (err instanceof BookingApiError && err.errorCode === "SLOT_UNAVAILABLE") {
				store.setError(err.message, { code: err.errorCode });
				await loadSlots({ append: false, preserveError: true });
				return;
			}
			if (err instanceof BookingApiError && err.errorCode === "VEHICLE_CONFLICT") {
				store.setError(err.message, { code: err.errorCode, showPortalLink: true });
				return;
			}
			await handleApiError(err);
		} finally {
			if (!destroyed) store.setLoading("otp", false);
		}
	}

	async function handleConfirmBooking({
		skipOtpCode = false,
		demoBypass = false,
		sessionVerified = false,
	} = {}) {
		const state = store.getState();
		if (state.loading.confirm) return;
		if (!validateCustomerDetails(state)) return;
		if (!state.selectedSlot) {
			store.setError("Please choose a drop-off time first.");
			return;
		}
		const useSessionVerified = Boolean(sessionVerified && store.isCurrentPhoneVerified());
		const useDemoBypass = Boolean(demoBypass && isDemoMode);
		if (!useSessionVerified && !useDemoBypass && !state.otp.challenge_id) {
			store.setError("Please send and enter your 6-digit SMS verification code first.");
			return;
		}
		const otpCode =
			useSessionVerified || useDemoBypass || skipOtpCode || state.otp.otp_verified
				? null
				: state.otp.code.trim();
		if (
			!useSessionVerified &&
			!useDemoBypass &&
			!skipOtpCode &&
			!state.otp.otp_verified &&
			(!otpCode || otpCode.length < 4)
		) {
			store.setError("Please enter the 6-digit verification code sent to your mobile phone.");
			return;
		}

		store.clearError();
		store.setLoading("confirm", true);
		try {
			const payload = {
				...buildBookingRequestPayload(state),
				idempotency_key: state.idempotency_key,
			};
			if (!useSessionVerified) {
				payload.challenge_id = useDemoBypass ? "demo-bypass" : state.otp.challenge_id;
				payload.otp_code = otpCode;
			}
			const res = await confirmSelfServeBooking(payload);
			if (destroyed) return;
			stopResendTimer();
			if (
				portalEnabled !== false &&
				res &&
				res.pin_to_drive &&
				(!res.pin_to_drive.status || res.pin_to_drive.status === "Not Prompted")
			) {
				pendingFocusId = "ism-booking-pin-input";
			}
			store.setConfirmation(res);
			if (typeof onBookingConfirmed === "function") {
				onBookingConfirmed(res);
			}
		} catch (err) {
			if (destroyed) return;
			if (err instanceof BookingApiError) {
				if (err.errorCode === "SLOT_UNAVAILABLE" && err.otpVerified) {
					store.markOtpVerifiedForSlotRetry(err.challengeId);
					store.setError(err.message, { code: err.errorCode });
					await loadSlots({ append: false, preserveError: true });
					return;
				}
				if (err.errorCode === "SLOT_UNAVAILABLE" && useSessionVerified) {
					store.setError(err.message, { code: err.errorCode });
					await loadSlots({ append: false, preserveError: true });
					return;
				}
				if (err.errorCode === "INVALID_CODE") {
					store.setOtpFailure({ attemptsRemaining: err.attemptsRemaining });
					const suffix =
						typeof err.attemptsRemaining === "number"
							? ` (${err.attemptsRemaining} ${err.attemptsRemaining === 1 ? "attempt" : "attempts"} remaining)`
							: "";
					store.setError(`${err.message}${suffix}`, { code: err.errorCode });
					return;
				}
				if (
					err.errorCode === "LOCKED_OUT" ||
					err.errorCode === "RATE_LIMITED" ||
					err.errorCode === "COOLDOWN_ACTIVE"
				) {
					store.setOtpFailure({
						lockedUntil: err.lockedUntil,
						retryAfterSeconds: err.retryAfterSeconds,
					});
					if (err.retryAfterSeconds) {
						startResendTimer();
					}
					const waitNote = err.retryAfterSeconds
						? ` Please wait ${err.retryAfterSeconds} seconds before trying again.`
						: "";
					store.setError(`${err.message}${waitNote}`, { code: err.errorCode });
					return;
				}
				if (err.errorCode === "VEHICLE_CONFLICT") {
					if (err.otpVerified) {
						store.markOtpVerifiedForSlotRetry(err.challengeId);
						store.setError(err.message, { code: err.errorCode, showPortalLink: true });
						await loadSlots({ append: false, preserveError: true });
						return;
					}
					store.setError(err.message, { code: err.errorCode, showPortalLink: true });
					return;
				}
				if (err.errorCode === "DUPLICATE_BOOKING") {
					store.setError(err.message, { code: err.errorCode, showPortalLink: true });
					return;
				}
			}
			await handleApiError(err);
		} finally {
			if (!destroyed) store.setLoading("confirm", false);
		}
	}

	async function handleApiError(err) {
		if (err instanceof BookingApiError) {
			if (err.errorCode === "DUPLICATE_BOOKING" || err.errorCode === "VEHICLE_CONFLICT") {
				store.setError(err.message, { code: err.errorCode, showPortalLink: true });
				return;
			}
			if (err.errorCode === "FORM_EXPIRED") {
				const refreshed = await refreshFormNonce();
				if (refreshed) {
					store.setError("Your booking session was refreshed. Please submit again to continue.", {
						code: err.errorCode,
					});
					return;
				}
				store.setError(`${err.message} Please refresh this page to continue.`, {
					code: err.errorCode,
				});
				return;
			}
			if (err.retryAfterSeconds) {
				store.setOtpFailure({ retryAfterSeconds: err.retryAfterSeconds });
				startResendTimer();
			}
			store.setError(err.message, { code: err.errorCode });
			return;
		}
		store.setError("An unexpected error occurred. Please try again or call the shop.");
	}

	async function handleSaveBookingPin() {
		const state = store.getState();
		if (state.pin && state.pin.submitting) return;
		const bookingRef = state.confirmation && state.confirmation.booking_reference;
		if (!bookingRef) return;
		const pinValue = (state.pin && state.pin.code ? state.pin.code : "").trim();
		if (!/^\d{4}$/.test(pinValue)) {
			store.setPinError("Please enter an exact 4-digit numeric PIN (0000–9999).");
			return;
		}
		store.setPinSubmitting(true);
		try {
			const res = await submitBookingPinToDrive({
				schedule_entry: bookingRef,
				pin: pinValue,
			});
			if (destroyed) return;
			store.setPinUpdated(res && res.pin_to_drive, "PIN-to-Drive saved securely.");
			if (typeof notify === "function") {
				notify("PIN-to-Drive saved securely.", "success");
			}
		} catch (err) {
			if (!destroyed) {
				store.setPinError((err && err.message) || "Unable to save PIN-to-Drive. Please try again.");
			}
		}
	}

	async function handleOptOutBookingPin() {
		const state = store.getState();
		if (state.pin && state.pin.submitting) return;
		const bookingRef = state.confirmation && state.confirmation.booking_reference;
		if (!bookingRef) return;
		store.setPinSubmitting(true);
		try {
			const res = await optOutBookingPinToDrive({ schedule_entry: bookingRef });
			if (destroyed) return;
			store.setPinUpdated(res && res.pin_to_drive, "Recorded: No PIN-to-Drive enabled.");
			if (typeof notify === "function") {
				notify("Recorded: No PIN-to-Drive enabled.", "info");
			}
		} catch (err) {
			if (!destroyed) {
				store.setPinError(
					(err && err.message) || "Unable to update PIN-to-Drive preference. Please try again."
				);
			}
		}
	}

	function updateStepper(step) {
		const items = stepperEl.querySelectorAll(".ism-stepper__item");
		for (const item of items) {
			const itemStep = Number(item.getAttribute("data-step"));
			item.classList.toggle("is-active", itemStep === step);
			item.classList.toggle("is-completed", itemStep < step);
			if (itemStep === step) {
				item.setAttribute("aria-current", "step");
			} else {
				item.removeAttribute("aria-current");
			}
		}
	}

	function renderStatusRegion(state) {
		const nodes = [];
		if (state.errorBanner) {
			const canOpenVisits =
				state.errorBanner.showPortalLink &&
				portalEnabled !== false &&
				typeof onOpenVisits === "function";
			const banner = el(
				"div",
				{ className: "ism-banner ism-banner--error", role: "alert" },
				el("div", { textContent: state.errorBanner.message }),
				canOpenVisits
					? el("button", {
							type: "button",
							className: "ism-banner__link",
							onClick: () => onOpenVisits(),
							textContent: "Manage your existing appointment",
						})
					: null
			);
			nodes.push(banner);
		}
		if (state.infoBanner) {
			nodes.push(
				el(
					"div",
					{ className: "ism-banner ism-banner--info" },
					el("div", { textContent: state.infoBanner })
				)
			);
		}
		statusEl.replaceChildren(...nodes);
	}

	function renderColorInputBlock(state, missingColor) {
		const currentColorLower = (state.vehicle.color || "").trim().toLowerCase();
		const colorChips = VEHICLE_COLOR_PRESETS.map((preset) => {
			const isSelected = currentColorLower === preset.toLowerCase();
			return el("button", {
				type: "button",
				className: `ism-color-chip${isSelected ? " is-selected" : ""}`,
				"aria-pressed": isSelected ? "true" : "false",
				onClick: () => store.setVehicleColor(preset),
				textContent: preset,
			});
		});

		return el(
			"div",
			{ className: "ism-field-grid" },
			el(
				"div",
				{ className: "ism-field" },
				el(
					"label",
					{ className: "ism-field__label", for: "ism-vehicle-color" },
					"Vehicle Color ",
					el("span", { className: "ism-field__required", textContent: "*" })
				),
				el("div", { className: "ism-color-chips", role: "group", "aria-label": "Common vehicle colors" }, colorChips),
				el("input", {
					id: "ism-vehicle-color",
					className: `ism-input${missingColor ? " is-invalid" : ""}`,
					type: "text",
					maxlength: "60",
					required: true,
					"aria-invalid": missingColor ? "true" : null,
					placeholder: "e.g. Pearl White, Stealth Grey, or custom wrap color",
					value: state.vehicle.color,
					onInput: (e) => store.setVehicleColor(e.target.value),
				}),
				missingColor
					? el("span", { className: "ism-field__error", role: "alert", textContent: "Vehicle color is required." })
					: null
			)
		);
	}

	function renderStep1(state) {
		const hasSavedVehicles = Array.isArray(state.savedVehicles) && state.savedVehicles.length > 0;
		const missingModel = step1Attempted && !state.vehicle.model;
		const missingColor = step1Attempted && !(state.vehicle.color && state.vehicle.color.trim());

		if (hasSavedVehicles && state.vehicleMode === "saved") {
			const savedCards = state.savedVehicles.map((v, idx) => {
				const vKey = store.savedVehicleKey(v, idx);
				const isSelected = state.selectedSavedKey === vKey;
				return el(
					"button",
					{
						type: "button",
						className: `ism-saved-vehicle-card${isSelected ? " is-selected" : ""}`,
						"aria-pressed": isSelected ? "true" : "false",
						onClick: () => store.selectSavedVehicle(v, idx),
					},
					el(
						"div",
						{ className: "ism-saved-vehicle-card__body" },
						renderVehicleDisplayNode(v, { showVin: false }),
						v.vehicle_generation
							? el("span", {
									className: "ism-saved-vehicle-card__meta",
									textContent: v.vehicle_generation,
								})
							: null
					),
					el("span", {
						className: "ism-model-card__check",
						"aria-hidden": "true",
						textContent: isSelected ? "✓" : "",
					})
				);
			});

			const needsColor = Boolean(state.vehicle.model && !(state.vehicle.color && state.vehicle.color.trim()));

			return el(
				"section",
				{ className: "ism-card", "aria-labelledby": "ism-step1-title" },
				el("h2", { id: "ism-step1-title", className: "ism-card__title", textContent: "Select Your Vehicle" }),
				el("p", {
					className: "ism-card__text",
					textContent: "Pick one of your saved vehicles below, or book for a different vehicle.",
				}),
				el(
					"div",
					{ className: "ism-saved-vehicle-grid", role: "group", "aria-label": "Saved vehicles" },
					savedCards,
					el(
						"button",
						{
							type: "button",
							className: "ism-saved-vehicle-card ism-saved-vehicle-card--new",
							onClick: () => store.setVehicleMode("new"),
						},
						el("span", { textContent: "+ Book for a different vehicle" })
					)
				),
				needsColor ? renderColorInputBlock(state, missingColor) : null,
				el(
					"div",
					{ className: "ism-actions-row" },
					el("span", {
						className: "ism-field__hint",
						textContent: canProceedStep1(state) ? "" : "Select a vehicle to continue.",
					}),
					el("button", {
						type: "button",
						className: "ism-btn ism-btn-primary",
						disabled: state.loading.packages || !state.vehicle.model,
						onClick: () => loadPackagesForVehicle(),
						textContent: state.loading.packages ? "Loading Services..." : "Continue to Services",
					})
				)
			);
		}

		const models = Array.isArray(activeBoot.vehicle_models) ? activeBoot.vehicle_models : [];
		const minYear = Number(activeBoot.vehicle_year_min) || 2008;
		const maxYear = Number(activeBoot.vehicle_year_max) || new Date().getFullYear() + 1;

		const yearOptions = [el("option", { value: "", textContent: "Select model year (optional)" })];
		for (let y = maxYear; y >= minYear; y -= 1) {
			yearOptions.push(
				el("option", {
					value: String(y),
					selected: state.vehicle.year === y ? "selected" : null,
					textContent: String(y),
				})
			);
		}

		const modelButtons = models.map((modelName) => {
			const isSelected = state.vehicle.model === modelName;
			return el(
				"button",
				{
					type: "button",
					className: `ism-model-card${isSelected ? " is-selected" : ""}`,
					"aria-pressed": isSelected ? "true" : "false",
					onClick: () => store.setVehicleModel(modelName),
				},
				el("span", { textContent: modelName }),
				el("span", {
					className: "ism-model-card__check",
					"aria-hidden": "true",
					textContent: isSelected ? "✓" : "",
				})
			);
		});

		return el(
			"section",
			{ className: "ism-card", "aria-labelledby": "ism-step1-title" },
			el(
				"div",
				{ className: "ism-card__header" },
				el(
					"div",
					null,
					el("h2", { id: "ism-step1-title", className: "ism-card__title", textContent: "Select Your Vehicle" }),
					el("p", {
						className: "ism-card__text",
						textContent:
							"Choose your model and color (and license plate if handy) so our team can identify your car easily at drop-off.",
					})
				),
				hasSavedVehicles
					? el("button", {
							type: "button",
							className: "ism-btn-link",
							onClick: () => store.setVehicleMode("saved"),
							textContent: "Use a Saved Vehicle",
						})
					: null
			),
			el("div", { className: "ism-model-grid", role: "group", "aria-label": "Vehicle model" }, modelButtons),
			missingModel
				? el("div", { className: "ism-field__error", role: "alert", textContent: "Please select a vehicle model." })
				: null,
			renderColorInputBlock(state, missingColor),
			el(
				"div",
				{ className: "ism-field-grid ism-field-grid--two" },
				el(
					"div",
					{ className: "ism-field" },
					el("label", { className: "ism-field__label", for: "ism-vehicle-year", textContent: "Model Year" }),
					el(
						"select",
						{
							id: "ism-vehicle-year",
							className: "ism-select",
							value: state.vehicle.year ? String(state.vehicle.year) : "",
							onChange: (e) => store.setVehicleYear(e.target.value),
						},
						yearOptions
					)
				),
				el(
					"div",
					{ className: "ism-field" },
					el("label", {
						className: "ism-field__label",
						for: "ism-vehicle-plate",
						textContent: "License Plate (Optional)",
					}),
					el("input", {
						id: "ism-vehicle-plate",
						className: "ism-input ism-input--upper",
						type: "text",
						maxlength: "20",
						autocomplete: "off",
						placeholder: "e.g. ABCD 123",
						value: state.vehicle.license_plate,
						onInput: (e) => store.setLicensePlate(e.target.value),
					})
				)
			),
			(() => {
				const genMatches = matchingGenerationsForVehicle(state.vehicle.model, state.vehicle.year);
				if (!genMatches.length) return null;
				if (genMatches.length === 1 && state.vehicle.year) {
					return el(
						"div",
						{ className: "ism-field" },
						el("span", {
							className: "ism-price-pill",
							textContent: `Generation: ${genMatches[0].short_label || genMatches[0].generation_name}`,
						})
					);
				}
				const genOptions = [
					el("option", {
						value: "",
						textContent: state.vehicle.year
							? "Select vehicle generation (split model year — optional)"
							: "All generations (optional)",
					}),
				];
				genMatches.forEach((entry) => {
					genOptions.push(
						el("option", {
							value: entry.generation_name,
							selected: state.vehicle.generation === entry.generation_name ? "selected" : null,
							textContent: entry.short_label || entry.generation_name,
						})
					);
				});
				return el(
					"div",
					{ className: "ism-field" },
					el("label", {
						className: "ism-field__label",
						for: "ism-vehicle-generation",
						textContent: "Vehicle Generation",
					}),
					el(
						"select",
						{
							id: "ism-vehicle-generation",
							className: "ism-select",
							value: state.vehicle.generation || "",
							onChange: (e) => store.setVehicleGeneration(e.target.value),
						},
						genOptions
					)
				);
			})(),
			el(
				"div",
				{ className: "ism-field-grid" },
				el(
					"div",
					{ className: "ism-field" },
					el("label", {
						className: "ism-field__label",
						for: "ism-vehicle-vin",
						textContent: "VIN (Optional)",
					}),
					el("input", {
						id: "ism-vehicle-vin",
						className: "ism-input ism-input--upper",
						type: "text",
						maxlength: "17",
						autocomplete: "off",
						placeholder: "e.g. 5YJ3E1EA... (17 characters)",
						value: state.vehicle.vin,
						onInput: (e) => store.setVin(e.target.value),
					}),
					el("span", {
						className: "ism-field__hint",
						textContent: "Optional — helps us pre-check exact parts compatibility.",
					})
				)
			),
			el(
				"div",
				{ className: "ism-actions-row" },
				el("span", {
					className: "ism-field__hint",
					textContent: canProceedStep1(state) ? "" : "Model and color are required.",
				}),
				el("button", {
					type: "button",
					className: "ism-btn ism-btn-primary",
					disabled: state.loading.packages,
					onClick: () => loadPackagesForVehicle(),
					textContent: state.loading.packages ? "Loading Services..." : "Continue to Services",
				})
			)
		);
	}

	function renderStep2(state) {
		const query = state.packageSearch.trim().toLowerCase();
		const filtered = state.packagesCatalog.filter((pkg) => {
			if (!query) return true;
			const haystack = `${pkg.title || ""} ${pkg.summary || ""}`.toLowerCase();
			return haystack.includes(query);
		});
		const selectedCount = state.selectedPackageIds.length;
		const atCap = selectedCount >= maxPackages;

		let listContent;
		if (state.loading.packages) {
			listContent = el("div", { className: "ism-loading-state", textContent: "Loading compatible services..." });
		} else if (filtered.length === 0) {
			listContent = el(
				"div",
				{ className: "ism-empty-state" },
				el("p", {
					className: "ism-card__text",
					textContent:
						state.packagesCatalog.length === 0
							? "No online service packages matched this vehicle. Please call us and our team will be happy to schedule your visit."
							: "No services matched your search. Try a different keyword or clear the filter.",
				}),
				shop.phone
					? el("a", {
							className: "ism-btn ism-btn-primary",
							href: `tel:${String(shop.phone).replace(/\s+/g, "")}`,
							textContent: `Call ${shop.phone}`,
						})
					: null
			);
		} else {
			listContent = el(
				"div",
				{ className: "ism-package-list" },
				filtered.map((pkg) => {
					const isSelected = state.selectedPackageIds.includes(pkg.package_id);
					const isDisabled = !isSelected && atCap;
					return el(
						"button",
						{
							type: "button",
							className: `ism-package-card${isSelected ? " is-selected" : ""}`,
							"aria-pressed": isSelected ? "true" : "false",
							disabled: isDisabled,
							onClick: () => store.togglePackage(pkg.package_id),
						},
						el(
							"div",
							{ className: "ism-package-card__body" },
							el("div", { className: "ism-package-card__title", textContent: pkg.title || "" }),
							pkg.applicable_generation
								? el("div", {
										className: "ism-package-card__summary",
										textContent: `Generation: ${pkg.applicable_generation}`,
									})
								: null,
							pkg.summary
								? el("div", { className: "ism-package-card__summary", textContent: pkg.summary })
								: null
						),
						el(
							"div",
							{ className: "ism-package-card__meta" },
							pkg.price_display_label
								? el("span", { className: "ism-price-pill", textContent: pkg.price_display_label })
								: null,
							el("span", {
								className: "ism-check-indicator",
								"aria-hidden": "true",
								textContent: isSelected ? "✓" : "",
							})
						)
					);
				})
			);
		}

		const stickyFooter = el(
			"div",
			{ className: "ism-sticky-bar" },
			el(
				"div",
				{ className: "ism-sticky-bar__inner" },
				el("span", {
					className: "ism-sticky-bar__count",
					textContent:
						selectedCount === 1 ? "1 service selected" : `${selectedCount} services selected`,
				}),
				el("button", {
					type: "button",
					className: "ism-btn ism-btn-primary",
					disabled: selectedCount === 0 || state.loading.slots,
					onClick: () => loadSlots({ append: false }),
					textContent: state.loading.slots ? "Checking Times..." : "Choose Drop-Off Time",
				})
			)
		);

		return [
			el(
				"section",
				{ className: "ism-card", "aria-labelledby": "ism-step2-title" },
				el(
					"div",
					{ className: "ism-card__header" },
					el(
						"div",
						null,
						el("h2", { id: "ism-step2-title", className: "ism-card__title", textContent: "Choose Services" }),
						el("p", {
							className: "ism-card__text",
							textContent: `Select up to ${maxPackages} services for your visit.`,
						})
					),
					el("button", {
						type: "button",
						className: "ism-btn-link",
						onClick: () => store.setStep(1),
						textContent: "Change Vehicle",
					})
				),
				el("div", { className: "ism-summary-strip" }, renderVehicleSummaryPill(state)),
				state.packagesCatalog.length > 0
					? el(
							"div",
							{ className: "ism-search-row" },
							el("input", {
								id: "ism-package-search",
								className: "ism-input ism-search-input",
								type: "search",
								placeholder: "Search services...",
								"aria-label": "Search services",
								value: state.packageSearch,
								onInput: (e) => store.setPackageSearch(e.target.value),
							}),
							el("span", {
								className: "ism-limit-note",
								textContent: `${selectedCount} / ${maxPackages} selected`,
							})
						)
					: null,
				listContent
			),
			stickyFooter,
		];
	}

	function renderStep3(state) {
		const days = state.slotsWindow.days || [];
		const activeDay = days.find((d) => d.date === state.selectedDate) || days[0] || null;
		const chosenPackages = selectedPackagesList(state);
		const isDirectConfirm = Boolean(state.otp.otp_verified && state.otp.challenge_id);

		let slotsContent;
		if (state.loading.slots) {
			slotsContent = el("div", { className: "ism-loading-state", textContent: "Finding open drop-off times..." });
		} else if (days.length === 0) {
			slotsContent = el(
				"div",
				{ className: "ism-empty-state" },
				el("p", {
					className: "ism-card__text",
					textContent: "No open drop-off times were found in this date range.",
				}),
				!state.slotsWindow.exhausted
					? el("button", {
							type: "button",
							className: "ism-btn ism-btn-secondary",
							disabled: state.loading.moreSlots,
							onClick: () => loadSlots({ append: true }),
							textContent: state.loading.moreSlots ? "Loading..." : "Load More Dates",
						})
					: shop.phone
						? el("a", {
								className: "ism-btn ism-btn-primary",
								href: `tel:${String(shop.phone).replace(/\s+/g, "")}`,
								textContent: `Call ${shop.phone}`,
							})
						: null
			);
		} else {
			const datePills = days.map((day) => {
				const label = formatDatePillLabel(day.date);
				const isActive = activeDay && day.date === activeDay.date;
				return el(
					"button",
					{
						type: "button",
						className: `ism-date-pill${isActive ? " is-active" : ""}`,
						"aria-pressed": isActive ? "true" : "false",
						onClick: () => store.selectDate(day.date),
					},
					el("span", { textContent: label.top }),
					el("span", { className: "ism-date-pill__sub", textContent: label.bottom })
				);
			});

			const timeChips = (activeDay ? activeDay.slots || [] : []).map((slot) => {
				const isSelected =
					state.selectedSlot &&
					state.selectedSlot.date === slot.date &&
					state.selectedSlot.customer_arrival_time === slot.customer_arrival_time;
				return el("button", {
					type: "button",
					className: `ism-slot-chip${isSelected ? " is-selected" : ""}`,
					"aria-pressed": isSelected ? "true" : "false",
					onClick: () => store.selectSlot(slot),
					textContent: slot.display_time || slot.customer_arrival_hhmm || "",
				});
			});

			slotsContent = [
				el("div", { className: "ism-date-strip", role: "group", "aria-label": "Available dates" }, datePills),
				el("div", { className: "ism-slot-grid", role: "group", "aria-label": "Available drop-off times" }, timeChips),
				!state.slotsWindow.exhausted
					? el(
							"div",
							{ className: "ism-load-more-wrap" },
							el("button", {
								type: "button",
								className: "ism-btn ism-btn-secondary",
								disabled: state.loading.moreSlots,
								onClick: () => loadSlots({ append: true }),
								textContent: state.loading.moreSlots ? "Loading More Dates..." : "Load More Dates",
							})
						)
					: null,
			];
		}

		return el(
			"section",
			{ className: "ism-card", "aria-labelledby": "ism-step3-title" },
			el(
				"div",
				{ className: "ism-card__header" },
				el(
					"div",
					null,
					el("h2", { id: "ism-step3-title", className: "ism-card__title", textContent: "Choose Drop-Off Time" }),
					el("p", {
						className: "ism-card__text",
						textContent: "Pick a date and drop-off time that works best for you.",
					})
				),
				el("button", {
					type: "button",
					className: "ism-btn-link",
					onClick: () => store.setStep(2),
					textContent: "Edit Services",
				})
			),
			el(
				"div",
				{ className: "ism-summary-strip" },
				renderVehicleSummaryPill(state),
				chosenPackages.map((pkg) => el("span", { className: "ism-summary-pill", textContent: pkg.title }))
			),
			slotsContent,
			el(
				"div",
				{ className: "ism-actions-row" },
				el("button", {
					type: "button",
					className: "ism-btn ism-btn-secondary",
					onClick: () => store.setStep(2),
					textContent: "Back",
				}),
				isDirectConfirm
					? el("button", {
							type: "button",
							className: "ism-btn ism-btn-primary",
							disabled: !state.selectedSlot || state.loading.confirm,
							onClick: () => handleConfirmBooking({ skipOtpCode: true }),
							textContent: state.loading.confirm
								? "Confirming Appointment..."
								: "Confirm New Drop-Off Time",
						})
					: el("button", {
							type: "button",
							className: "ism-btn ism-btn-primary",
							disabled: !state.selectedSlot,
							onClick: () => store.setStep(4),
							textContent: "Continue to Details",
						})
			)
		);
	}

	function renderStep4(state) {
		const chosenPackages = selectedPackagesList(state);
		const slotText = state.selectedSlot
			? `${formatFullDateLabel(state.selectedSlot.date)} at ${state.selectedSlot.display_time}`
			: "";
		const phoneVerifiedViaSession = store.isCurrentPhoneVerified();

		const waiterControl = policy.enable_waiter_preference
			? el(
					"div",
					{ className: "ism-field" },
					el("span", { className: "ism-field__label", textContent: "Visit Preference" }),
					el(
						"div",
						{ className: "ism-segmented", role: "group", "aria-label": "Visit preference" },
						["Drop-Off", "Waiter"].map((option) => {
							const selected = state.customer.waiter_preference === option;
							return el("button", {
								type: "button",
								className: `ism-segmented__btn${selected ? " is-selected" : ""}`,
								"aria-pressed": selected ? "true" : "false",
								onClick: () => store.setCustomerField("waiter_preference", option),
								textContent: option === "Waiter" ? "Waiting at Shop" : "Drop-Off",
							});
						})
					)
				)
			: null;

		const otpPanel =
			!phoneVerifiedViaSession && state.otp.sent
				? el(
						"div",
						{ className: "ism-otp-panel", "aria-labelledby": "ism-otp-heading" },
						el("h3", {
							id: "ism-otp-heading",
							className: "ism-otp-panel__title",
							textContent: "Verify Your Mobile Number",
						}),
						el("p", {
							className: "ism-otp-panel__sub",
							textContent: state.otp.phone_masked
								? `Enter the 6-digit code sent via SMS to ${state.otp.phone_masked}.`
								: "Enter the 6-digit code sent via SMS to your mobile phone.",
						}),
						el(
							"div",
							{ className: "ism-field" },
							el("label", {
								className: "ism-field__label",
								for: "ism-otp-code-input",
								textContent: "6-Digit Verification Code",
							}),
							el("input", {
								id: "ism-otp-code-input",
								className: "ism-input ism-otp-input",
								type: "text",
								inputmode: "numeric",
								autocomplete: "one-time-code",
								maxlength: "6",
								placeholder: "000000",
								value: state.otp.code,
								onInput: (e) => store.setOtpCode(e.target.value),
							})
						),
						el(
							"div",
							{ className: "ism-otp-actions" },
							el("button", {
								type: "button",
								className: "ism-btn ism-btn-primary",
								disabled: state.loading.confirm || state.otp.code.length < 4,
								onClick: () => handleConfirmBooking(),
								textContent: state.loading.confirm
									? "Verifying & Confirming..."
									: "Verify & Confirm Booking",
							}),
							el("button", {
								type: "button",
								className: "ism-btn-link",
								disabled: state.loading.otp || state.otp.resend_seconds_left > 0,
								onClick: () => handleSendOtp(),
								textContent:
									state.otp.resend_seconds_left > 0
										? `Resend code in ${state.otp.resend_seconds_left}s`
										: state.loading.otp
											? "Sending..."
											: "Resend Code",
							})
						)
					)
				: null;

		const subtitleText = phoneVerifiedViaSession
			? "Your mobile number is already verified via your portal session. Review your details and confirm."
			: isDemoMode
				? "Demo Mode: SMS verification is bypassed. Enter your details to confirm."
				: "We will text a 6-digit code to confirm your appointment.";

		let submitLabel;
		if (phoneVerifiedViaSession) {
			submitLabel = state.loading.confirm ? "Confirming Appointment..." : "Confirm Appointment";
		} else if (isDemoMode) {
			submitLabel = state.loading.confirm
				? "Confirming Appointment..."
				: "Confirm Appointment (Demo Mode)";
		} else {
			submitLabel = state.loading.otp ? "Sending Code..." : "Send Verification Code";
		}

		return el(
			"section",
			{ className: "ism-card", "aria-labelledby": "ism-step4-title" },
			el(
				"div",
				{ className: "ism-card__header" },
				el(
					"div",
					null,
					el("h2", { id: "ism-step4-title", className: "ism-card__title", textContent: "Your Details & Verification" }),
					el("p", { className: "ism-card__text", textContent: subtitleText })
				),
				el("button", {
					type: "button",
					className: "ism-btn-link",
					onClick: () => store.setStep(3),
					textContent: "Change Time",
				})
			),
			el(
				"div",
				{ className: "ism-summary-strip" },
				renderVehicleSummaryPill(state),
				slotText ? el("span", { className: "ism-summary-pill", textContent: slotText }) : null,
				chosenPackages.map((pkg) => el("span", { className: "ism-summary-pill", textContent: pkg.title }))
			),
			el(
				"form",
				{
					className: "ism-field-grid",
					onSubmit: (e) => {
						e.preventDefault();
						if (phoneVerifiedViaSession) {
							handleConfirmBooking({ sessionVerified: true });
						} else if (isDemoMode) {
							handleConfirmBooking({ demoBypass: true });
						} else if (state.otp.sent) {
							handleConfirmBooking();
						} else {
							handleSendOtp();
						}
					},
				},
				el(
					"div",
					{ className: "ism-field" },
					el(
						"label",
						{ className: "ism-field__label", for: "ism-customer-name" },
						"Full Name",
						el("span", { className: "ism-field__required", "aria-hidden": "true", textContent: "*" })
					),
					el("input", {
						id: "ism-customer-name",
						className: "ism-input",
						type: "text",
						required: true,
						autocomplete: "name",
						placeholder: "Jane Doe",
						value: state.customer.customer_name,
						onInput: (e) => store.setCustomerField("customer_name", e.target.value),
					})
				),
				el(
					"div",
					{ className: "ism-field-grid ism-field-grid--two" },
					el(
						"div",
						{ className: "ism-field" },
						el(
							"label",
							{ className: "ism-field__label", for: "ism-customer-phone" },
							"Mobile Phone",
							el("span", { className: "ism-field__required", "aria-hidden": "true", textContent: "*" })
						),
						el("input", {
							id: "ism-customer-phone",
							className: "ism-input",
							type: "tel",
							required: true,
							autocomplete: "tel",
							placeholder: "(555) 234-5678",
							value: state.customer.phone,
							onInput: (e) => store.setCustomerField("phone", e.target.value),
						}),
						phoneVerifiedViaSession
							? el("span", {
									className: "ism-verified-badge",
									role: "status",
									textContent: "✓ Mobile number verified via your portal session",
								})
							: el("span", {
									className: "ism-field__hint",
									textContent: isDemoMode
										? "Used to look up your visit in the Customer Portal (no SMS sent in Demo Mode)."
										: "SMS verification code will be sent to this number.",
								})
					),
					el(
						"div",
						{ className: "ism-field" },
						el(
							"label",
							{ className: "ism-field__label", for: "ism-customer-email" },
							policy.require_email ? "Email Address" : "Email Address (Optional)",
							policy.require_email
								? el("span", { className: "ism-field__required", "aria-hidden": "true", textContent: "*" })
								: null
						),
						el("input", {
							id: "ism-customer-email",
							className: "ism-input",
							type: "email",
							required: Boolean(policy.require_email),
							autocomplete: "email",
							placeholder: "you@example.com",
							value: state.customer.email,
							onInput: (e) => store.setCustomerField("email", e.target.value),
						})
					)
				),
				waiterControl,
				el(
					"div",
					{ className: "ism-field" },
					el("label", {
						className: "ism-field__label",
						for: "ism-customer-notes",
						textContent: "Visit Notes (Optional)",
					}),
					el("textarea", {
						id: "ism-customer-notes",
						className: "ism-textarea",
						maxlength: "500",
						placeholder: "Share any helpful details about your visit...",
						value: state.customer.notes,
						onInput: (e) => store.setCustomerField("notes", e.target.value),
					})
				),
				phoneVerifiedViaSession || !state.otp.sent
					? el(
							"div",
							{ className: "ism-actions-row" },
							el("button", {
								type: "button",
								className: "ism-btn ism-btn-secondary",
								onClick: () => store.setStep(3),
								textContent: "Back",
							}),
							el("button", {
								type: "submit",
								className: "ism-btn ism-btn-primary",
								disabled: phoneVerifiedViaSession || isDemoMode ? state.loading.confirm : state.loading.otp,
								textContent: submitLabel,
							})
						)
					: null
			),
			otpPanel
		);
	}

	function renderStep5PinCard(state, conf) {
		if (portalEnabled === false) {
			return null;
		}
		const sessionReady = Boolean(conf.portal_handoff && conf.portal_handoff.session_established);
		if (!conf.booking_reference || !sessionReady || !conf.pin_to_drive) {
			return null;
		}

		const pin = state.pin || {};
		const status = pin.status || "Not Prompted";
		const disclaimer =
			pin.disclaimer ||
			"Your 4-digit PIN-to-Drive is encrypted at rest, accessible only to authorized shop technicians while your vehicle is in service, and permanently purged as soon as your vehicle is released.";

		let bodyNode;
		if (status === "Provided") {
			bodyNode = el(
				"div",
				{ className: "ism-pin-resolved" },
				el(
					"div",
					null,
					el("div", {
						className: "ism-pin-masked",
						"aria-label": "PIN-to-Drive stored",
						textContent: pin.masked_display || "••••",
					}),
					el("p", {
						className: "ism-pin-note",
						textContent:
							"Stored encrypted for shop technicians only. Automatically erased when your vehicle is released.",
					})
				),
				el("button", {
					type: "button",
					className: "ism-btn ism-btn-secondary",
					onClick: () => {
						pendingFocusId = "ism-booking-pin-input";
						store.setPinModalOpen(true);
					},
					textContent: "Update PIN",
				})
			);
		} else if (status === "Opted Out") {
			bodyNode = el(
				"div",
				{ className: "ism-pin-resolved" },
				el("p", {
					className: "ism-pin-note",
					textContent: "You indicated that No PIN-to-Drive is enabled on this vehicle.",
				}),
				el("button", {
					type: "button",
					className: "ism-btn ism-btn-secondary",
					onClick: () => {
						pendingFocusId = "ism-booking-pin-input";
						store.setPinModalOpen(true);
					},
					textContent: "Add 4-Digit PIN",
				})
			);
		} else {
			bodyNode = el(
				"div",
				{ className: "ism-pin-resolved" },
				el("p", {
					className: "ism-pin-note",
					textContent: "If your vehicle uses PIN-to-Drive, share it securely so our team can move it into the bay.",
				}),
				el("button", {
					type: "button",
					className: "ism-btn ism-btn-primary",
					onClick: () => {
						pendingFocusId = "ism-booking-pin-input";
						store.setPinModalOpen(true);
					},
					textContent: "Set 4-Digit PIN",
				})
			);
		}

		return el(
			"section",
			{ id: "ism-booking-pin-card", className: "ism-pin-card", "aria-labelledby": "ism-booking-pin-heading" },
			el(
				"div",
				{ className: "ism-pin-card__head" },
				el("h3", {
					id: "ism-booking-pin-heading",
					className: "ism-pin-card__title",
					textContent: "Vehicle PIN-to-Drive",
				}),
				el("span", {
					className: `ism-status-badge${status === "Provided" ? " ism-status-badge--ok" : ""}`,
					textContent: status === "Not Prompted" ? "Action Requested" : status,
				})
			),
			el("p", { className: "ism-pin-card__disclaimer", textContent: disclaimer }),
			pin.feedback
				? el("div", { className: "ism-banner ism-banner--info", role: "status", textContent: pin.feedback })
				: null,
			bodyNode
		);
	}

	function renderStep5PinModal(state, conf) {
		if (portalEnabled === false) {
			return null;
		}
		const sessionReady = Boolean(conf.portal_handoff && conf.portal_handoff.session_established);
		const pin = state.pin || {};
		if (!conf.booking_reference || !sessionReady || !conf.pin_to_drive || !pin.modalOpen) {
			return null;
		}

		const status = pin.status || "Not Prompted";
		const isUpdate = status === "Provided" || status === "Opted Out";
		const disclaimer =
			pin.disclaimer ||
			"Your 4-digit PIN-to-Drive is encrypted at rest, accessible only to authorized shop technicians while your vehicle is in service, and permanently purged as soon as your vehicle is released.";

		return el(
			"div",
			{
				id: "ism-booking-pin-modal",
				className: "ism-modal-backdrop",
				role: "dialog",
				"aria-modal": "true",
				"aria-labelledby": "ism-booking-pin-modal-heading",
				onClick: (e) => {
					if (e.target === e.currentTarget && !pin.submitting) {
						store.setPinModalOpen(false);
					}
				},
			},
			el(
				"div",
				{ className: "ism-modal" },
				el(
					"div",
					{ className: "ism-pin-card__head" },
					el("h3", {
						id: "ism-booking-pin-modal-heading",
						className: "ism-pin-card__title",
						textContent: isUpdate ? "Update Vehicle PIN-to-Drive" : "Does Your Vehicle Use PIN-to-Drive?",
					}),
					el("button", {
						type: "button",
						className: "ism-modal__close",
						"aria-label": "Close PIN-to-Drive dialog",
						disabled: Boolean(pin.submitting),
						onClick: () => store.setPinModalOpen(false),
						textContent: "×",
					})
				),
				el("p", { className: "ism-pin-card__disclaimer", textContent: disclaimer }),
				pin.error
					? el("div", { className: "ism-banner ism-banner--error", role: "alert", textContent: pin.error })
					: null,
				el(
					"form",
					{
						className: "ism-pin-form",
						onSubmit: (e) => {
							e.preventDefault();
							handleSaveBookingPin();
						},
					},
					el(
						"div",
						{ className: "ism-field" },
						el("label", {
							className: "ism-field__label",
							for: "ism-booking-pin-input",
							textContent: "4-Digit Numeric PIN-to-Drive",
						}),
						el("input", {
							id: "ism-booking-pin-input",
							className: "ism-input ism-pin-input",
							type: "password",
							inputmode: "numeric",
							pattern: "\\d{4}",
							maxlength: "4",
							autocomplete: "off",
							placeholder: "••••",
							value: pin.code || "",
							disabled: Boolean(pin.submitting),
							onInput: (e) => store.setPinCode(e.target.value),
						})
					),
					el(
						"div",
						{ className: "ism-pin-actions" },
						el("button", {
							type: "submit",
							id: "ism-booking-pin-save-btn",
							className: "ism-btn ism-btn-primary",
							disabled: Boolean(pin.submitting) || (pin.code || "").length !== 4,
							textContent: pin.submitting ? "Encrypting & Saving..." : "Save 4-Digit PIN",
						}),
						el("button", {
							type: "button",
							id: "ism-booking-pin-optout-btn",
							className: "ism-btn ism-btn-secondary",
							disabled: Boolean(pin.submitting),
							onClick: () => handleOptOutBookingPin(),
							textContent: "No PIN-to-Drive enabled",
						}),
						el("button", {
							type: "button",
							className: "ism-btn-link",
							disabled: Boolean(pin.submitting),
							onClick: () => store.setPinModalOpen(false),
							textContent: isUpdate ? "Cancel" : "Skip for now",
						})
					)
				)
			)
		);
	}

	function renderStep5(state) {
		const conf = state.confirmation || {};
		const appt = conf.appointment || {};
		const pkgs = Array.isArray(conf.packages) ? conf.packages : [];
		const notes = conf.notifications || {};

		const badges = [
			el("span", {
				className: `ism-status-badge${notes.sms_sent ? " ism-status-badge--ok" : ""}`,
				textContent: notes.sms_sent
					? "SMS Confirmation Sent"
					: isDemoMode
						? "SMS Bypassed (Demo Mode)"
						: "SMS Confirmation Pending",
			}),
		];
		if (notes.email_requested) {
			badges.push(
				el("span", {
					className: `ism-status-badge${notes.email_sent ? " ism-status-badge--ok" : ""}`,
					textContent: notes.email_sent ? "Email Confirmation Sent" : "Email Confirmation Pending",
				})
			);
		}

		return [
			el(
				"section",
				{ className: "ism-card", "aria-labelledby": "ism-step5-title" },
				el("div", { className: "ism-confirm-badge", textContent: "✓ Appointment Confirmed" }),
				el("h2", { id: "ism-step5-title", className: "ism-card__title", textContent: "You Are All Set" }),
				el("p", {
					className: "ism-card__text",
					textContent: "Your appointment has been reserved. Keep your reference number handy for check-in.",
				}),
				el(
					"div",
					{ className: "ism-confirm-datetime" },
					el("div", { className: "ism-confirm-datetime__label", textContent: "Confirmed Drop-Off Time" }),
					el("div", {
						className: "ism-confirm-datetime__value",
						textContent: appt.display_datetime || "",
					})
				),
				el(
					"div",
					{ className: "ism-receipt-grid" },
					el(
						"div",
						{ className: "ism-receipt-row" },
						el("span", { className: "ism-receipt-row__label", textContent: "Booking Reference" }),
						el("span", { className: "ism-receipt-row__value", textContent: conf.booking_reference || "" })
					),
					conf.vehicle_info || conf.vehicle_display || state.vehicle.model
						? el(
								"div",
								{ className: "ism-receipt-row" },
								el("span", { className: "ism-receipt-row__label", textContent: "Vehicle" }),
								el(
									"span",
									{ className: "ism-receipt-row__value" },
									renderVehicleDisplayNode(conf.vehicle_info || state.vehicle || conf.vehicle_display, {
										showVin: false,
									})
								)
							)
						: null,
					conf.waiter_preference
						? el(
								"div",
								{ className: "ism-receipt-row" },
								el("span", { className: "ism-receipt-row__label", textContent: "Visit Preference" }),
								el("span", { className: "ism-receipt-row__value", textContent: conf.waiter_preference })
							)
						: null
				),
				pkgs.length > 0
					? el(
							"ul",
							{ className: "ism-receipt-services", "aria-label": "Selected services" },
							pkgs.map((pkg) =>
								el(
									"li",
									{ className: "ism-receipt-services__item" },
									el("span", { textContent: pkg.title || "" }),
									pkg.price_display_label
										? el("span", { textContent: pkg.price_display_label })
										: null
								)
							)
						)
					: null,
				el("div", { className: "ism-status-badges" }, badges),
				renderStep5PinCard(state, conf),
				el(
					"div",
					{ className: "ism-actions-row" },
					portalEnabled !== false && typeof onOpenVisits === "function"
						? el("button", {
								type: "button",
								className: "ism-btn ism-btn-primary",
								onClick: () => onOpenVisits(conf),
								textContent: "View in My Visits",
							})
						: null,
					el("button", {
						type: "button",
						className: "ism-btn ism-btn-secondary",
						onClick: () => {
							stopResendTimer();
							step1Attempted = false;
							store.resetForNewBooking();
						},
						textContent: "Book Another Appointment",
					})
				)
			),
			renderStep5PinModal(state, conf),
		];
	}

	function render(state) {
		if (destroyed) return;
		const activeEl = document.activeElement;
		const activeId = activeEl && activeEl.id ? activeEl.id : null;
		const isTextInput =
			activeEl && (activeEl.tagName === "INPUT" || activeEl.tagName === "TEXTAREA");
		const selStart =
			isTextInput && typeof activeEl.selectionStart === "number" ? activeEl.selectionStart : null;
		const selEnd =
			isTextInput && typeof activeEl.selectionEnd === "number" ? activeEl.selectionEnd : null;

		updateStepper(state.step);
		renderStatusRegion(state);

		let stepContent;
		if (state.step === 1) {
			stepContent = renderStep1(state);
		} else if (state.step === 2) {
			stepContent = renderStep2(state);
		} else if (state.step === 3) {
			stepContent = renderStep3(state);
		} else if (state.step === 4) {
			stepContent = renderStep4(state);
		} else {
			stepContent = renderStep5(state);
		}

		if (Array.isArray(stepContent)) {
			stepMountEl.replaceChildren(...stepContent.filter(Boolean));
		} else if (stepContent) {
			stepMountEl.replaceChildren(stepContent);
		}

		const targetFocusId = pendingFocusId || activeId;
		pendingFocusId = null;
		if (targetFocusId) {
			const nextFocus = document.getElementById(targetFocusId);
			if (nextFocus && typeof nextFocus.focus === "function") {
				nextFocus.focus({ preventScroll: true });
				if (
					selStart !== null &&
					selEnd !== null &&
					targetFocusId === activeId &&
					typeof nextFocus.setSelectionRange === "function"
				) {
					try {
						nextFocus.setSelectionRange(selStart, selEnd);
					} catch {
						// Some input types (e.g. email) do not support setSelectionRange.
					}
				}
			}
		}
	}

	const unsubscribe = store.subscribe(render);
	if (prefill) {
		store.applyPrefill(prefill);
	} else {
		render(store.getState());
	}

	return {
		destroy() {
			destroyed = true;
			stopResendTimer();
			unsubscribe();
			container.replaceChildren();
		},
		updatePrefill(nextPrefill) {
			if (destroyed) return;
			store.applyPrefill(nextPrefill || null);
		},
	};
}
