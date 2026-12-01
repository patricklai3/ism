/**
 * Event Card Renderer for /tech Layer 3 Exception Chat Board.
 * Renders MEDIA_CAPTURE, TEXT (TECH / MANAGER / AI replies), and STATE_MUTATION.
 */

import { getMediaUrl } from "./api.js";

export function escapeHtml(str) {
	return String(str ?? "")
		.replace(/&/g, "&amp;")
		.replace(/</g, "&lt;")
		.replace(/>/g, "&gt;")
		.replace(/"/g, "&quot;")
		.replace(/'/g, "&#39;");
}

function formatShortTime(ts) {
	if (!ts) return "";
	const normalized = String(ts).includes("T") ? String(ts) : String(ts).replace(" ", "T");
	const d = new Date(normalized);
	if (Number.isNaN(d.getTime())) return String(ts);
	return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function buildEventHeader(event) {
	const actor = event.actor_type || "SYSTEM";
	const userLabel =
		event.actor_user && actor !== "AI" && actor !== "SYSTEM"
			? `<span>${escapeHtml(event.actor_user)}</span>`
			: "";
	const intentHtml = event.intent_tag
		? `<span class="intent-badge">${escapeHtml(event.intent_tag)}</span>`
		: "";

	return `
		<div class="event-card__header">
			<div class="event-card__actor-group">
				<span class="actor-pill actor-pill--${escapeHtml(actor)}">${escapeHtml(actor)}</span>
				${userLabel}
				${intentHtml}
			</div>
			<time datetime="${escapeHtml(event.event_timestamp || "")}">${escapeHtml(formatShortTime(event.event_timestamp))}</time>
		</div>
	`;
}

function renderSystemNotificationPill(event) {
	const meta = event.metadata || {};
	const lines = String(event.body_text || "").split("\n").filter(Boolean);
	const headline = lines[0] || meta.title || event.intent_tag || "System Update";
	const details = lines.slice(1).join(" ") || meta.details || "";
	const refDt = meta.reference_doctype;
	const refName = meta.reference_name;

	let deskLink = "";
	if (refDt && refName) {
		const slug = String(refDt).toLowerCase().replace(/\s+/g, "-");
		deskLink = `<a href="/app/${encodeURIComponent(slug)}/${encodeURIComponent(refName)}" target="_blank" rel="noopener">${escapeHtml(refName)}</a>`;
	}

	const el = document.createElement("article");
	el.className = `system-pill-card ${details ? "system-pill-card--multiline" : ""}`;
	el.dataset.eventName = event.name;
	el.innerHTML = `
		<div class="system-pill-card__main">
			<span class="actor-pill actor-pill--SYSTEM">SYSTEM</span>
			<strong>${escapeHtml(headline)}</strong>
			${meta.category ? `<span class="meta-chip">${escapeHtml(meta.category)}</span>` : ""}
			${deskLink}
		</div>
		<time>${escapeHtml(formatShortTime(event.event_timestamp))}</time>
		${details ? `<div class="system-pill-card__details">${escapeHtml(details)}</div>` : ""}
	`;
	return el;
}

function renderCaptureCard(event, { onOpenLightbox } = {}) {
	const isAiText = event.actor_type === "AI" && event.payload_type === "TEXT";
	const el = document.createElement("article");
	el.className = `event-card event-card--capture${isAiText ? " event-card--ai" : ""}`;
	el.dataset.eventName = event.name;

	const mediaList = Array.isArray(event.media_attachments) ? event.media_attachments : [];
	const audioItems = [];
	const photoItems = [];

	for (const item of mediaList) {
		const mime = String(item.content_type || item.mime_type || "").toLowerCase();
		const url = item.url || (item.file_ref ? getMediaUrl(event.name, item.file_ref) : "");
		if (!url) continue;
		if (mime.startsWith("audio/")) {
			audioItems.push({ ...item, url });
		} else if (mime.startsWith("image/")) {
			photoItems.push({ ...item, url });
		}
	}

	const audioHtml = audioItems
		.map(
			(a) => `
			<div class="media-audio-wrap">
				<audio controls preload="metadata" src="${escapeHtml(a.url)}"></audio>
				<span class="event-card__meta-stamp">${escapeHtml(a.filename || "Voice note")}</span>
			</div>
		`
		)
		.join("");

	const photoHtml = photoItems.length
		? `<div class="media-photo-grid">${photoItems
				.map(
					(p) =>
						`<img class="media-photo-thumb" src="${escapeHtml(p.url)}" alt="${escapeHtml(p.filename || "Photo")}" loading="lazy" data-lightbox-src="${escapeHtml(p.url)}" />`
				)
				.join("")}</div>`
		: "";

	const transcriptHtml = event.transcript
		? `
		<details class="transcript-accordion">
			<summary>View Voice Transcript</summary>
			<div class="transcript-accordion__text">${escapeHtml(event.transcript)}</div>
		</details>
	`
		: "";

	const meta = event.metadata || {};
	const stampHtmlParts = [];
	if (meta.bay_id) stampHtmlParts.push(`<span>${escapeHtml(`Bay: ${meta.bay_id}`)}</span>`);
	const vehStampHtml = window.ISMVehicleDisplay
		? window.ISMVehicleDisplay.renderHtml(meta.vehicle_info || meta, {
				showVin: true,
				fallback: "",
		  })
		: meta.vin
			? `<span>${escapeHtml(`VIN: ${meta.vin}`)}</span>`
			: "";
	if (vehStampHtml) stampHtmlParts.push(vehStampHtml);
	if (meta.tech_id) stampHtmlParts.push(`<span>${escapeHtml(`Tech: ${meta.tech_id}`)}</span>`);

	const stampHtml = stampHtmlParts.length
		? `<div class="event-card__meta-stamp">${stampHtmlParts.join("")}</div>`
		: "";

	el.innerHTML = `
		${buildEventHeader(event)}
		${event.body_text ? `<div class="event-card__body">${escapeHtml(event.body_text)}</div>` : ""}
		${audioHtml}
		${photoHtml}
		${transcriptHtml}
		${stampHtml}
	`;

	if (onOpenLightbox) {
		for (const img of el.querySelectorAll(".media-photo-thumb")) {
			img.addEventListener("click", () => onOpenLightbox(img.dataset.lightboxSrc));
		}
	}

	return el;
}

export function renderEventCard(event, handlers = {}) {
	if (!event || event.payload_type === "ACTION_CARD") {
		return document.createDocumentFragment();
	}
	if (event.payload_type === "STATE_MUTATION") {
		return renderSystemNotificationPill(event);
	}
	return renderCaptureCard(event, handlers);
}
