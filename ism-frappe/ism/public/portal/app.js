/**
 * ISM Unified Customer Portal Bootstrap, Persistent Navigation & Visit Hub Controller (Vanilla ES Module).
 * - Strips ?token / ?booking_token immediately on boot via window.history.replaceState
 * - Persistent portal header + role="tablist" navigation (My Visits | Book Appointment) across auth/unauth states
 * - Routes between SMS-only OTP Gate, Authenticated Visit Hub, and Unified Self-Serve Booking
 * - Strictly binary status banners (Scheduled, Being Worked On, Done & Ready for Pickup, Cancelled)
 *   with ZERO ETA, countdowns, progress bars, or mid-work checkmarks
 */

import {
	escapeHtml,
	getPortalBootstrap,
	getPortalHub,
	setCsrfToken,
	stripQueryTokens,
} from "./api.js";
import { openScopeUpgradeModal, renderAuthGate, renderHeaderAuthControls } from "./auth.js";
import { mountBookingFlow } from "./booking.js";
import { fetchBookingConfig } from "./booking_api.js";
import { renderInvoicesSection } from "./invoices.js";
import { renderPaymentsSection } from "./payments.js";
import { renderPhoneKeyTopBanner } from "./phone_key.js";
import { openPinModal, renderPinSection, renderQuoteSection } from "./quote_pin.js";
import { renderAppointmentSection } from "./reschedule.js";

function ensureToastStack() {
	let stack = document.querySelector("#portal-toast-stack");
	if (!stack) {
		stack = document.createElement("div");
		stack.id = "portal-toast-stack";
		stack.className = "portal-toast-stack";
		stack.setAttribute("aria-live", "polite");
		document.body.appendChild(stack);
	}
	return stack;
}

function notify(message, tone = "info") {
	const stack = ensureToastStack();
	const toast = document.createElement("div");
	toast.className = `portal-toast ${tone === "success" ? "portal-toast--success" : tone === "error" ? "portal-toast--error" : ""}`;
	toast.textContent = message;
	stack.appendChild(toast);
	window.setTimeout(() => {
		toast.remove();
	}, 4500);
}

function readBootConfig(root) {
	try {
		const raw = root.dataset.portalBoot;
		return raw ? JSON.parse(raw) : {};
	} catch {
		return {};
	}
}

function syncUrlForView(view) {
	try {
		if (!window.history || typeof window.history.replaceState !== "function") {
			return;
		}
		const url = new URL(window.location.href);
		const isBookAlias = url.pathname === "/book" || url.pathname === "/book/";
		if (view === "book") {
			if (isBookAlias) {
				return;
			}
			url.searchParams.set("view", "book");
		} else {
			if (isBookAlias) {
				url.pathname = "/portal";
			}
			url.searchParams.delete("view");
		}
		const qs = url.searchParams.toString();
		const cleanPath = `${url.pathname}${qs ? `?${qs}` : ""}${url.hash || ""}`;
		window.history.replaceState({}, document.title, cleanPath);
	} catch {
		// Ignore malformed URL edge cases in non-standard environments
	}
}

function renderBinaryStatusBanner(status, shop) {
	const code = status?.code || "scheduled";
	const label = status?.label || "Scheduled";
	let detail = "";

	if (code === "scheduled" && status?.appointment) {
		const dt =
			status.appointment.display_datetime ||
			`${status.appointment.display_date || ""} ${status.appointment.display_time || ""}`.trim();
		detail = dt ? `Drop-off: ${dt}` : "";
	} else if (code === "ready_for_pickup") {
		const pickupHours = status?.pickup_hours || shop?.pickup_hours_text || "";
		if (status?.vehicle_released) {
			detail = "Vehicle released. Payment receipts and invoice copies remain available below.";
		} else {
			detail = pickupHours ? `Pickup hours: ${pickupHours}` : "Your vehicle is ready for pickup.";
		}
	} else if (code === "being_worked_on") {
		detail = "Your vehicle is currently being serviced by our team.";
	} else if (code === "cancelled") {
		detail = "This visit has been cancelled.";
	}

	return `
		<section class="portal-status-banner portal-status--${escapeHtml(code)}" aria-label="Visit status">
			<div class="portal-status-banner__kicker">Current Visit Status</div>
			<h2 class="portal-status-banner__label">${escapeHtml(label)}</h2>
			${detail ? `<p class="portal-status-banner__detail">${escapeHtml(detail)}</p>` : ""}
		</section>
	`;
}

function renderVehicleCard(visit) {
	const vehicle = visit?.vehicle;
	if (!vehicle) {
		return "";
	}
	const fallbackLabel =
		[vehicle.model_year, vehicle.color, vehicle.model || vehicle.manufacturer]
			.filter(Boolean)
			.join(" ") ||
		vehicle.label ||
		"Vehicle";
	const titleHtml = window.ISMVehicleDisplay
		? window.ISMVehicleDisplay.renderHtml(vehicle, {
				showVin: false,
				extraClass: "ism-veh--responsive-tight",
				fallback: fallbackLabel,
		  })
		: escapeHtml(fallbackLabel);

	return `
		<section class="portal-card portal-card--vehicle">
			<div class="portal-card__header">
				<div>
					<h2 class="portal-card__title">${titleHtml}</h2>
					<p class="portal-card__subtitle">
						${visit.repair_order ? `Repair Order #${escapeHtml(visit.repair_order)}` : `Booking #${escapeHtml(visit.schedule_entry || "")}`}
					</p>
				</div>
			</div>
			<div class="portal-grid-2">
				${
					vehicle.color
						? `<div class="portal-kv portal-kv--color"><span class="portal-kv__label">Color</span><span class="portal-kv__value">${escapeHtml(vehicle.color)}</span></div>`
						: ""
				}
				${
					vehicle.license_plate
						? `<div class="portal-kv portal-kv--plate"><span class="portal-kv__label">License Plate</span><span class="portal-kv__value">${escapeHtml(vehicle.license_plate)}</span></div>`
						: ""
				}
				${
					vehicle.vin
						? `<div class="portal-kv portal-kv--vin"><span class="portal-kv__label">VIN</span><span class="portal-kv__value">${escapeHtml(vehicle.vin)}</span></div>`
						: ""
				}
			</div>
		</section>
	`;
}

function createPortalController(root, boot) {
	const portalEnabled = boot.shop?.portal_enabled !== false;
	const initialView = !portalEnabled ? "book" : boot.initial_view === "book" ? "book" : "visits";

	const state = {
		activeView: initialView,
		hub: null,
		shop: boot.shop || {},
		bookingBoot: boot.booking || null,
		bookingInstance: null,
		pinPromptedVisits: new Set(),
		tokenError: boot.token_error || null,
	};

	function currentShop() {
		return state.hub?.shop || state.shop || boot.shop || {};
	}

	function destroyBooking() {
		if (state.bookingInstance) {
			state.bookingInstance.destroy();
			state.bookingInstance = null;
		}
	}

	function renderHeaderAndNav() {
		const shop = currentShop();
		const visitsCount = Array.isArray(state.hub?.visits) ? state.hub.visits.length : 0;
		const headerEl = root.querySelector("#portal-shell-header");
		const navEl = root.querySelector("#portal-shell-nav");

		if (headerEl) {
			headerEl.innerHTML = `
				<div class="portal-header__brand">
					<h1>${escapeHtml(shop.company_name || "Customer Portal")}</h1>
					<div class="portal-header__meta">
						${shop.support_phone ? `<span>Support: ${escapeHtml(shop.support_phone)}</span>` : ""}
						${state.hub?.session?.phone_masked ? `<span>Signed in: ${escapeHtml(state.hub.session.phone_masked)}</span>` : ""}
					</div>
				</div>
				<div class="portal-header__actions" id="portal-header-auth-controls"></div>
			`;

			const controlsEl = headerEl.querySelector("#portal-header-auth-controls");
			if (state.hub && controlsEl) {
				renderHeaderAuthControls(controlsEl, {
					session: state.hub.session,
					onSignOut: handleSignedOut,
					onOpenUpgrade: () =>
						openScopeUpgradeModal({
							shop,
							onUpgraded: handleHubUpdated,
							notify,
						}),
					notify,
				});
			}
		}

		if (navEl) {
			navEl.innerHTML = `
				${
					portalEnabled
						? `
					<button
						type="button"
						role="tab"
						id="portal-tab-visits"
						class="portal-nav__tab ${state.activeView === "visits" ? "is-active" : ""}"
						aria-selected="${state.activeView === "visits" ? "true" : "false"}"
						aria-controls="portal-view-slot"
						data-view="visits"
					>
						<span>My Visits</span>
						${visitsCount > 0 ? `<span class="portal-nav__badge">${visitsCount}</span>` : ""}
					</button>
				`
						: ""
				}
				<button
					type="button"
					role="tab"
					id="portal-tab-book"
					class="portal-nav__tab ${state.activeView === "book" ? "is-active" : ""}"
					aria-selected="${state.activeView === "book" ? "true" : "false"}"
					aria-controls="portal-view-slot"
					data-view="book"
				>
					<span>Book Appointment</span>
				</button>
			`;

			navEl.querySelectorAll(".portal-nav__tab").forEach((tabBtn) => {
				tabBtn.addEventListener("click", () => {
					const targetView = tabBtn.dataset.view;
					if (targetView && targetView !== state.activeView) {
						setActiveView(targetView);
					}
				});
			});
		}
	}

	function ensureShellMounted() {
		if (root.querySelector("#portal-view-slot")) {
			renderHeaderAndNav();
			return;
		}
		root.innerHTML = `
			<div class="portal-container">
				<header class="portal-header" id="portal-shell-header"></header>
				<nav class="portal-nav" id="portal-shell-nav" role="tablist" aria-label="Customer portal navigation"></nav>
				<div id="portal-view-slot" role="tabpanel"></div>
			</div>
		`;
		renderHeaderAndNav();
	}

	function handleHubUpdated(nextHub) {
		if (!nextHub) {
			return;
		}
		state.hub = nextHub;
		state.tokenError = null;
		renderHeaderAndNav();
		if (state.activeView === "visits") {
			renderVisitsView();
		} else if (state.bookingInstance) {
			state.bookingInstance.updatePrefill(nextHub.booking_prefill || null);
		}
	}

	function handleSignedOut(res) {
		if (res && res.csrf_token) {
			setCsrfToken(res.csrf_token);
		}
		state.hub = null;
		state.pinPromptedVisits.clear();
		renderHeaderAndNav();
		if (state.bookingInstance) {
			state.bookingInstance.updatePrefill(null);
		}
		if (state.activeView === "visits") {
			renderVisitsView();
		}
	}

	async function handleBookingConfirmed(conf) {
		if (conf?.portal_handoff?.csrf_token) {
			setCsrfToken(conf.portal_handoff.csrf_token);
		}
		if (!portalEnabled) {
			return;
		}
		try {
			const res = await getPortalBootstrap({
				active_schedule_entry: conf?.booking_reference || undefined,
			});
			if (res && res.csrf_token) {
				setCsrfToken(res.csrf_token);
			}
			if (res && res.authenticated && res.hub) {
				state.hub = res.hub;
				renderHeaderAndNav();
				if (state.bookingInstance) {
					state.bookingInstance.updatePrefill(res.hub.booking_prefill || null);
				}
			}
		} catch {
			// Confirmation receipt remains visible even if background hub refresh fails
		}
	}

	async function handleOpenVisitsFromBooking(conf = null) {
		if (!portalEnabled) {
			return;
		}
		try {
			const res = await getPortalBootstrap({
				active_schedule_entry: conf?.booking_reference || undefined,
			});
			if (res && res.csrf_token) {
				setCsrfToken(res.csrf_token);
			}
			if (res && res.authenticated && res.hub) {
				state.hub = res.hub;
			}
		} catch {
			// Fall through to Visits view (will show cached hub or OTP gate)
		}
		setActiveView("visits");
	}

	async function handleRefreshNonce() {
		const nextCfg = await fetchBookingConfig();
		if (nextCfg && typeof nextCfg === "object") {
			state.bookingBoot = { ...(state.bookingBoot || {}), ...nextCfg };
		}
		return state.bookingBoot;
	}

	function renderVisitsView() {
		destroyBooking();
		ensureShellMounted();
		const viewSlot = root.querySelector("#portal-view-slot");
		if (!viewSlot) return;
		viewSlot.setAttribute("aria-labelledby", "portal-tab-visits");

		const shop = currentShop();
		if (!state.hub) {
			renderAuthGate(viewSlot, {
				shop,
				tokenError: state.tokenError,
				bookingEnabled: state.bookingBoot?.enabled !== false,
				onSwitchToBook: () => setActiveView("book"),
				onAuthenticated: (nextHub) => {
					handleHubUpdated(nextHub);
				},
			});
			return;
		}

		const hub = state.hub;
		const visits = Array.isArray(hub.visits) ? hub.visits : [];
		const activeVisit = hub.active_visit || null;

		const switcherHtml =
			visits.length > 1
				? `
			<nav class="portal-visit-switcher" aria-label="Your service visits">
				${visits
					.map((item) => {
						const isActive = activeVisit && item.visit_key === activeVisit.visit_key;
						const badges = Array.isArray(item.action_required_badges) ? item.action_required_badges : [];
						const fallbackPillTitle =
							item.vehicle_label || item.repair_order || item.schedule_entry || "Visit";
						const pillTitleHtml = window.ISMVehicleDisplay
							? window.ISMVehicleDisplay.renderHtml(item.vehicle_info || item, {
									showVin: false,
									extraClass: "ism-veh--responsive-tight",
									fallback: fallbackPillTitle,
							  })
							: escapeHtml(fallbackPillTitle);
						return `
							<button
								type="button"
								class="portal-visit-pill ${isActive ? "is-active" : ""}"
								data-visit-ro="${escapeHtml(item.repair_order || "")}"
								data-visit-se="${escapeHtml(item.schedule_entry || "")}"
							>
								<span class="portal-visit-pill__title">${pillTitleHtml}</span>
								<span class="portal-visit-pill__meta">${escapeHtml(item.status_label || "")}</span>
								${badges.length ? `<span class="portal-badge portal-badge--warning">${escapeHtml(badges[0])}</span>` : ""}
							</button>
						`;
					})
					.join("")}
			</nav>
		`
				: "";

		const readOnlyBannerHtml =
			activeVisit && activeVisit.is_read_only
				? `
			<div class="portal-readonly-banner" role="status">
				<strong>Closed / Released (Read-Only):</strong> Mutating visit actions are locked. Your payment receipts and invoice PDF download/email remain available below.
			</div>
		`
				: "";

		viewSlot.innerHTML = `
			<div class="portal-visits-stack">
				${
					shop.demo_mode || boot.demo_mode
						? `<div class="portal-alert portal-alert--info" role="status"><strong>Demo Mode Active</strong> — SMS verification and Repair Order parts-stock gates are bypassed.</div>`
						: ""
				}
				${switcherHtml}
				${
					activeVisit
						? `
					<div id="portal-slot-phone-key-banner"></div>
					${readOnlyBannerHtml}
					${renderBinaryStatusBanner(activeVisit.status, shop)}
					${renderVehicleCard(activeVisit)}
					<div id="portal-slot-appointment"></div>
					<div id="portal-slot-pin"></div>
					<div id="portal-slot-quote"></div>
					<div id="portal-slot-payments"></div>
					<div id="portal-slot-invoices"></div>
				`
						: `
					<section class="portal-card">
						<h2 class="portal-card__title">No Active Visits Found</h2>
						<p class="portal-help">There are currently no service visits or bookings linked to this session.</p>
						${
							state.bookingBoot?.enabled !== false
								? `
							<div class="portal-inline-actions" style="margin-top: 14px;">
								<button type="button" class="portal-btn portal-btn--primary" id="portal-empty-book-btn">
									Book an Appointment
								</button>
							</div>
						`
								: ""
						}
					</section>
				`
				}
			</div>
		`;

		const emptyBookBtn = viewSlot.querySelector("#portal-empty-book-btn");
		if (emptyBookBtn) {
			emptyBookBtn.addEventListener("click", () => setActiveView("book"));
		}

		viewSlot.querySelectorAll(".portal-visit-pill").forEach((pill) => {
			pill.addEventListener("click", async () => {
				const nextRo = pill.dataset.visitRo || undefined;
				const nextSe = pill.dataset.visitSe || undefined;
				try {
					const nextHub = await getPortalHub({
						active_ro: nextRo,
						active_schedule_entry: nextSe,
					});
					handleHubUpdated(nextHub);
				} catch (err) {
					notify(err.message || "Unable to switch visits right now.", "error");
				}
			});
		});

		if (!activeVisit) {
			return;
		}

		const triggerPinPrompt = (visit) => {
			const currentVisit = visit || state.hub?.active_visit || activeVisit;
			openPinModal({
				repairOrder: currentVisit.repair_order || null,
				scheduleEntry: currentVisit.schedule_entry || null,
				pinState: currentVisit.pin_to_drive,
				isUpdate: false,
				onHubUpdated: handleHubUpdated,
				notify,
			});
		};

		renderPhoneKeyTopBanner(viewSlot.querySelector("#portal-slot-phone-key-banner"), {
			visit: activeVisit,
			onHubUpdated: handleHubUpdated,
			notify,
		});

		renderAppointmentSection(viewSlot.querySelector("#portal-slot-appointment"), {
			visit: activeVisit,
			onHubUpdated: handleHubUpdated,
			notify,
		});

		renderPinSection(viewSlot.querySelector("#portal-slot-pin"), {
			visit: activeVisit,
			onHubUpdated: handleHubUpdated,
			notify,
		});

		renderQuoteSection(viewSlot.querySelector("#portal-slot-quote"), {
			visit: activeVisit,
			onHubUpdated: handleHubUpdated,
			notify,
		});

		renderPaymentsSection(viewSlot.querySelector("#portal-slot-payments"), {
			visit: activeVisit,
			onHubUpdated: handleHubUpdated,
			notify,
		});

		renderInvoicesSection(viewSlot.querySelector("#portal-slot-invoices"), {
			visit: activeVisit,
			notify,
		});

		const promptVisitKey = activeVisit.visit_key || activeVisit.repair_order || activeVisit.schedule_entry;
		if (
			promptVisitKey &&
			activeVisit.pin_to_drive?.prompt_required &&
			!activeVisit.is_read_only &&
			!state.pinPromptedVisits.has(promptVisitKey)
		) {
			state.pinPromptedVisits.add(promptVisitKey);
			triggerPinPrompt(activeVisit);
		}
	}

	function renderBookView() {
		destroyBooking();
		ensureShellMounted();
		const viewSlot = root.querySelector("#portal-view-slot");
		if (!viewSlot) return;
		viewSlot.setAttribute("aria-labelledby", "portal-tab-book");

		state.bookingInstance = mountBookingFlow(viewSlot, {
			bookingBoot: state.bookingBoot,
			prefill: state.hub?.booking_prefill || null,
			isAuthenticated: Boolean(state.hub),
			portalEnabled,
			onBookingConfirmed: handleBookingConfirmed,
			onOpenVisits: handleOpenVisitsFromBooking,
			onRefreshNonce: handleRefreshNonce,
			notify,
		});
	}

	function setActiveView(nextView, { syncUrl = true } = {}) {
		const resolved = !portalEnabled ? "book" : nextView === "book" ? "book" : "visits";
		state.activeView = resolved;
		if (syncUrl) {
			syncUrlForView(resolved);
		}
		if (resolved === "book") {
			renderBookView();
		} else {
			renderVisitsView();
		}
	}

	async function start() {
		if (boot.authenticated && portalEnabled) {
			try {
				const res = await getPortalBootstrap({
					active_ro: boot.active_ro || undefined,
					active_schedule_entry: boot.active_schedule_entry || undefined,
				});
				if (res && res.csrf_token) {
					setCsrfToken(res.csrf_token);
				}
				if (res && res.shop) {
					state.shop = res.shop;
				}
				if (res && res.authenticated && res.hub) {
					state.hub = res.hub;
				}
			} catch (err) {
				state.tokenError =
					err.message ||
					"Unable to restore your portal session. Please sign in with your mobile number.";
			}
		}

		setActiveView(state.activeView, { syncUrl: false });
	}

	return { start };
}

async function bootPortal() {
	const root = document.querySelector("#ism-portal-root");
	if (!root) {
		return;
	}

	const boot = readBootConfig(root);
	if (boot.csrf_token) {
		setCsrfToken(boot.csrf_token);
	}

	// Immediately remove raw ?token / ?booking_token from URL bar
	stripQueryTokens();

	const controller = createPortalController(root, boot);
	await controller.start();
}

if (document.readyState === "loading") {
	document.addEventListener("DOMContentLoaded", bootPortal);
} else {
	bootPortal();
}
