/*!
 * Flatsome – Vídeo na Galeria do Produto (atualizado com suporte a MP4 nativo)
 * Insere o vídeo do produto como slide e miniatura na galeria (Flickity) do Flatsome.
 * Mantém 100% de compatibilidade com YouTube/Vimeo (iframe) e adiciona player HTML5 <video> para MP4.
 */
(function ($, window, document) {
	'use strict';

	var DATA = window.FVG_DATA;
	if (!$ || !DATA || !DATA.embedUrl) {
		return;
	}

	var i18n = DATA.i18n || {};
	var isMp4 = DATA.provider === 'mp4' || /\.mp4(?:[?#].*)?$/i.test(String(DATA.embedUrl));
	var position = parseInt(DATA.position, 10);
	if (isNaN(position) || position < 0) {
		position = 1;
	}

	var PLAY_SVG =
		'<svg viewBox="0 0 68 68" aria-hidden="true" focusable="false">' +
		'<circle class="fvg-play-bg" cx="34" cy="34" r="34"/>' +
		'<path class="fvg-play-fg" d="M27 21.5v25l20-12.5z"/>' +
		'</svg>';

	var state = {
		main: null,      // slider principal (.product-gallery-slider)
		nav: null,       // faixa de miniaturas (.product-thumbnails)
		slide: null,     // nosso slide de vídeo
		frame: null,     // área do player dentro do slide
		staticNav: null  // miniaturas criadas pelo plugin quando o produto não tem galeria
	};
	var initialized = false;
	var lastDrag = 0;

	/* ---------- utilidades ---------- */

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
			return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
		});
	}

	function mp4PreviewUrl(url) {
		var s = String(url || '');
		return s.indexOf('#') === -1 ? s + '#t=0.1' : s;
	}

	function closest(el, selector) {
		while (el && el.nodeType === 1) {
			if (el.matches ? el.matches(selector) : el.msMatchesSelector(selector)) {
				return el;
			}
			el = el.parentElement;
		}
		return null;
	}

	function getFlickity(el) {
		if (!el) {
			return null;
		}
		var inst = $(el).data('flickity');
		if (!inst && window.Flickity && typeof window.Flickity.data === 'function') {
			inst = window.Flickity.data(el);
		}
		return inst || null;
	}

	function childElements(el) {
		return Array.prototype.filter.call(el.children, function (c) {
			return !/^(SCRIPT|STYLE|TEMPLATE|NOSCRIPT)$/.test(c.tagName);
		});
	}

	function getCells(el) {
		var flkty = getFlickity(el);
		if (flkty && flkty.cells) {
			return flkty.cells.map(function (cell) { return cell.element; });
		}
		var slider = el.querySelector(':scope > .flickity-viewport > .flickity-slider');
		return childElements(slider || el);
	}

	function indexOfCell(el, cellEl) {
		return getCells(el).indexOf(cellEl);
	}

	function insertCell(container, cell, index) {
		var flkty = getFlickity(container);

		if (flkty && typeof flkty.insert === 'function') {
			flkty.insert(cell, Math.min(index, flkty.cells.length));
			if (typeof flkty.resize === 'function') {
				flkty.resize();
			}
			return;
		}

		if (container.classList.contains('flickity-enabled')) {
			try {
				$(container).flickity('insert', cell, index);
				return;
			} catch (e) { /* segue para inserção simples */ }
		}

		var kids = childElements(container);
		container.insertBefore(cell, kids[index] || null);
	}

	function ratioFromSetting(setting) {
		var m = /^\s*(\d+(?:\.\d+)?)\s*[:\/x]\s*(\d+(?:\.\d+)?)\s*$/.exec(String(setting || ''));
		return m ? m[1] + ' / ' + m[2] : null;
	}

	function ratioFromImg(img, fallback) {
		if (img) {
			var w = parseFloat(img.getAttribute('width'));
			var h = parseFloat(img.getAttribute('height'));
			if (w > 0 && h > 0) {
				return w + ' / ' + h;
			}
			if (img.naturalWidth && img.naturalHeight) {
				return img.naturalWidth + ' / ' + img.naturalHeight;
			}
		}
		return fallback;
	}

	function recentlyDragged() {
		return Date.now() - lastDrag < 250;
	}

	function trackDrag(el) {
		if (el) {
			$(el).on('dragStart.flickity dragMove.flickity dragEnd.flickity', function () {
				lastDrag = Date.now();
			});
		}
	}

	function onActivate(el, handler) {
		el.addEventListener('click', handler);
		el.addEventListener('keydown', function (e) {
			if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
				handler(e);
			}
		});
	}

	/* ---------- player ---------- */

	function posterHTML() {
		var media = '';
		if (DATA.poster) {
			media = '<img class="fvg-poster-img" src="' + esc(DATA.poster) + '" alt="" decoding="async">';
		} else if (isMp4) {
			media = '<video class="fvg-poster-video" src="' + esc(mp4PreviewUrl(DATA.embedUrl)) +
				'" muted playsinline preload="metadata" aria-hidden="true"></video>';
		}
		return (
			'<div class="fvg-poster" role="button" tabindex="0" aria-label="' + esc(i18n.play || 'Play') + '">' +
			media +
			'<span class="fvg-play">' + PLAY_SVG + '</span>' +
			'</div>'
		);
	}

	function bindPosterFallback(root) {
		var img = root.querySelector('.fvg-poster-img');
		if (!img || !DATA.posterFallback) {
			return;
		}
		var swapped = false;
		function swap() {
			if (swapped) {
				return;
			}
			swapped = true;
			img.classList.add('is-letterboxed');
			img.src = DATA.posterFallback;
		}
		function check() {
			if (!swapped && img.naturalWidth && img.naturalWidth <= 120) {
				swap();
			}
		}
		img.addEventListener('error', swap);
		img.addEventListener('load', check);
		if (img.complete) {
			check();
		}
	}

	function play() {
		var frame = state.frame;
		if (!frame || frame.classList.contains('is-playing')) {
			return;
		}
		frame.innerHTML = '';
		if (isMp4) {
			var video = document.createElement('video');
			video.className = 'fvg-video';
			video.src = DATA.embedUrl;
			video.setAttribute('controls', '');
			video.setAttribute('playsinline', '');
			video.setAttribute('preload', 'auto');
			video.setAttribute('controlsList', 'nodownload');
			if (DATA.poster) {
				video.poster = DATA.poster;
			}
			video.title = i18n.title || 'Video';
			frame.appendChild(video);
			frame.classList.add('is-playing');
			var promise = video.play();
			if (promise && typeof promise.catch === 'function') {
				promise.catch(function () { /* autoplay bloqueado pelo navegador; usuário pode clicar play */ });
			}
			return;
		}

		var iframe = document.createElement('iframe');
		iframe.src = DATA.embedUrl;
		iframe.title = i18n.title || 'Video';
		iframe.setAttribute('allow', 'accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share; fullscreen');
		iframe.setAttribute('allowfullscreen', '');
		iframe.setAttribute('referrerpolicy', 'strict-origin-when-cross-origin');
		iframe.setAttribute('frameborder', '0');

		frame.appendChild(iframe);
		frame.classList.add('is-playing');
	}

	function stop() {
		var frame = state.frame;
		if (!frame || !frame.classList.contains('is-playing')) {
			return;
		}
		var video = frame.querySelector('video');
		if (video) {
			try {
				video.pause();
				video.removeAttribute('src');
				video.load();
			} catch (e) { /* segue para restaurar poster */ }
		}
		frame.classList.remove('is-playing');
		frame.innerHTML = posterHTML();
		bindPosterFallback(frame);
	}

	function showVideoSlide() {
		var flkty = getFlickity(state.main);
		if (flkty) {
			var index = indexOfCell(state.main, state.slide);
			if (index > -1 && flkty.selectedIndex !== index) {
				flkty.select(index);
			}
		} else if (state.slide && state.slide.scrollIntoView && !closest(state.main, '.slider')) {
			state.slide.scrollIntoView({ behavior: 'smooth', block: 'center' });
		}
	}

	/* ---------- montagem ---------- */

	function buildSlide(ratio) {
		var slide = document.createElement('div');
		slide.className = 'fvg-slide';
		slide.setAttribute('data-fvg', 'slide');

		var frame = document.createElement('div');
		frame.className = 'fvg-frame fvg-provider-' + esc(isMp4 ? 'mp4' : (DATA.provider || 'video'));
		frame.style.aspectRatio = ratio;
		frame.innerHTML = posterHTML();
		bindPosterFallback(frame);

		slide.appendChild(frame);
		state.frame = frame;

		onActivate(slide, function (e) {
			if (!closest(e.target, '.fvg-poster') || recentlyDragged()) {
				return;
			}
			e.preventDefault();
			showVideoSlide();
			play();
		});

		return slide;
	}

	function buildNavCell(refImg) {
		var ratio = ratioFromImg(refImg, '1 / 1');
		var src = DATA.thumb || DATA.poster || '';
		var w = refImg ? refImg.getAttribute('width') : '';
		var h = refImg ? refImg.getAttribute('height') : '';
		var size = w && h ? ' width="' + esc(w) + '" height="' + esc(h) + '"' : '';
		var label = esc(i18n.thumb || 'Video');

		var media;
		if (src) {
			media = '<img class="fvg-thumb-img" src="' + esc(src) + '" alt="' + label + '"' + size + ' style="aspect-ratio:' + ratio + '" decoding="async">';
		} else if (isMp4) {
			media = '<video class="fvg-thumb-video" src="' + esc(mp4PreviewUrl(DATA.embedUrl)) +
				'" muted playsinline preload="metadata" aria-hidden="true" style="aspect-ratio:' + ratio + '"></video>';
		} else {
			media = '<span class="fvg-thumb-empty" style="aspect-ratio:' + ratio + '"></span>';
		}

		var col = document.createElement('div');
		col.className = 'col fvg-nav-cell';
		col.setAttribute('data-fvg', 'thumb');
		col.innerHTML =
			'<a class="fvg-thumb" role="button" tabindex="0" aria-label="' + label + '" title="' + label + '">' +
			media +
			'<span class="fvg-play fvg-play--small">' + PLAY_SVG + '</span>' +
			'</a>';

		onActivate(col, function (e) {
			if (recentlyDragged()) {
				return;
			}
			e.preventDefault();
			showVideoSlide();
			if (DATA.autoplayOnThumb) {
				play();
			}
		});

		return col;
	}

	function buildStaticNav(firstCell) {
		var firstImg = firstCell ? firstCell.querySelector('img') : null;
		var src = firstCell ? firstCell.getAttribute('data-thumb') : '';
		if (!src && firstImg) {
			src = firstImg.getAttribute('data-src') || firstImg.currentSrc || firstImg.getAttribute('src') || '';
		}
		if (!src) {
			return null;
		}

		var nav = document.createElement('div');
		nav.className = 'product-thumbnails thumbnails row row-small small-columns-4 fvg-static-nav';

		var first = document.createElement('div');
		first.className = 'col is-nav-selected first';
		first.innerHTML =
			'<a role="button" tabindex="0"><img src="' + esc(src) + '" alt="' + esc(firstImg ? firstImg.getAttribute('alt') : '') +
			'" width="100" height="100" style="aspect-ratio:1 / 1;object-fit:cover" decoding="async"></a>';
		onActivate(first, function (e) {
			e.preventDefault();
			var flkty = getFlickity(state.main);
			if (flkty) {
				flkty.select(0);
			} else {
				syncStaticNav(0);
			}
		});

		nav.appendChild(first);
		return nav;
	}

	function syncStaticNav(index) {
		if (!state.staticNav) {
			return;
		}
		childElements(state.staticNav).forEach(function (cell, i) {
			cell.classList.toggle('is-nav-selected', i === index);
		});
	}

	function onMainSelect() {
		var flkty = getFlickity(state.main);
		if (!flkty) {
			return;
		}
		if (flkty.selectedElement !== state.slide) {
			stop();
		}
		syncStaticNav(flkty.selectedIndex);
	}

	function findScope() {
		return (
			document.getElementById('product-' + DATA.productId) ||
			document.querySelector('.product-main') ||
			document.querySelector('.single-product div.product') ||
			document
		);
	}

	function isExcluded(el) {
		return !!closest(el, '.product-lightbox, .mfp-content, .related, .up-sells, .upsells, .cross-sells, .fvg-static-nav');
	}

	function findFirst(scope, selector) {
		var list = scope.querySelectorAll(selector);
		for (var i = 0; i < list.length; i++) {
			if (!isExcluded(list[i])) {
				return list[i];
			}
		}
		return null;
	}

	function removeFlatsomeButton() {
		var buttons = document.querySelectorAll('.product-video-popup');
		Array.prototype.forEach.call(buttons, function (btn) {
			if (!closest(btn, '.product-lightbox') && btn.parentNode) {
				btn.parentNode.removeChild(btn);
			}
		});
	}

	function init() {
		if (initialized) {
			return true;
		}

		var scope = findScope();
		var main = findFirst(scope, '.product-gallery-slider, .woocommerce-product-gallery__wrapper');
		if (!main) {
			return false;
		}
		initialized = true;
		state.main = main;

		removeFlatsomeButton();

		var mainCells = getCells(main);
		var firstCell = mainCells[0] || null;
		var firstImg = firstCell ? firstCell.querySelector('img') : null;
		var index = Math.min(position, mainCells.length);

		var ratio = ratioFromSetting(DATA.ratio) || ratioFromImg(firstImg, '1 / 1');
		state.slide = buildSlide(ratio);
		insertCell(main, state.slide, index);

		var nav = findFirst(scope, '.product-thumbnails');
		if (nav) {
			state.nav = nav;
			var navCells = getCells(nav);
			var refImg = navCells[0] ? navCells[0].querySelector('img') : null;
			insertCell(nav, buildNavCell(refImg), Math.min(index, navCells.length));
			trackDrag(nav);
		} else if (DATA.buildNav !== false && mainCells.length === 1) {
			var holder = closest(main, '.product-images') || main;
			var isWide = holder.classList.contains('slider-wrapper');
			var staticNav = isWide ? null : buildStaticNav(firstCell);
			if (staticNav) {
				insertCell(staticNav, buildNavCell(staticNav.querySelector('img')), Math.min(index, 1));
				holder.parentNode.insertBefore(staticNav, holder.nextSibling);
				state.staticNav = staticNav;
			}
		}

		trackDrag(main);
		$(main).on('select.flickity', onMainSelect);

		$(document.body).on('show_variation reset_image', 'form.variations_form', function () {
			window.setTimeout(onMainSelect, 0);
		});

		return true;
	}

	if (!init()) {
		if (document.readyState === 'loading') {
			document.addEventListener('DOMContentLoaded', init);
		}
		$(window).on('load', init);
	}
})(window.jQuery, window, document);
