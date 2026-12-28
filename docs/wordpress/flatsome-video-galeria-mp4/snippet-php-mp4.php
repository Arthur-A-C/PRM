<?php
/**
 * Trecho PHP para adicionar suporte a arquivos .mp4 diretos no plugin `flatsome-video-galeria`.
 *
 * Onde encaixar:
 *   Na função do plugin que analisa a URL lida de `wc_productdata_options[0]['_product_video']`
 *   e monta o array enviado para `window.FVG_DATA` (antes do fallback de YouTube/Vimeo).
 *
 * Regras:
 *   - Aceita URLs HTTP/HTTPS cujo path termine em `.mp4` (case-insensitive).
 *   - Define `provider => 'mp4'`, `embedUrl => esc_url_raw($url)`.
 *   - `poster` e `thumb` ficam vazios (o `fvg.js` exibe automaticamente o primeiro frame via `#t=0.1`),
 *     ou usam a imagem destacada do produto se o seu plugin já preferir preenchê-los.
 */

if (!function_exists('fvg_parse_mp4_video_data')) {
	function fvg_parse_mp4_video_data($url, $product_id) {
		if (!is_string($url) || $url === '') {
			return null;
		}
		$clean_url = trim($url);
		$path = wp_parse_url($clean_url, PHP_URL_PATH);
		$scheme = strtolower((string) wp_parse_url($clean_url, PHP_URL_SCHEME));
		if (!in_array($scheme, array('https', 'http'), true) || !$path) {
			return null;
		}
		if (!preg_match('/\.mp4$/i', $path)) {
			return null;
		}

		// Poster opcional: usa a imagem destacada apenas se quiser capa fixa em vez do frame do vídeo.
		$poster = '';
		$thumb = '';

		return array(
			'productId'      => (int) $product_id,
			'provider'       => 'mp4',
			'embedUrl'       => esc_url_raw($clean_url),
			'poster'         => $poster,
			'posterFallback' => '',
			'thumb'          => $thumb,
			'position'       => 1,
			'ratio'          => 'auto',
			'autoplayOnThumb'=> true,
			'buildNav'       => true,
			'i18n'           => array(
				'play'  => __('Reproduzir vídeo', 'flatsome-video-galeria'),
				'thumb' => __('Vídeo do produto', 'flatsome-video-galeria'),
				'title' => sprintf(__('Vídeo: %s', 'flatsome-video-galeria'), get_the_title($product_id)),
			),
		);
	}
}

/*
 * Exemplo de uso dentro do builder de `window.FVG_DATA` do plugin existente:
 *
 *   $mp4_data = fvg_parse_mp4_video_data($video_url, $product->get_id());
 *   if ($mp4_data !== null) {
 *       return $mp4_data;
 *   }
 *
 * (e mantenha abaixo o código existente para YouTube/Vimeo sem alterações).
 */
