# Atualização do plugin `flatsome-video-galeria` (Choice) para suporte a `.mp4`

O PRM já faz upload dos arquivos `.mp4` para `wp-content/uploads/` via `wp/v2/media` e grava a URL pública em `wc_productdata_options[0]._product_video` (preservando os demais campos do metadado Flatsome).

Hoje o plugin **`flatsome-video-galeria`** em `choicetech.com.br` reconhece apenas YouTube/Vimeo e sempre cria `<iframe>`. Para reproduzir `.mp4` direto na galeria do produto, siga os passos abaixo no WordPress da Choice:

## 1. Faça backup do plugin atual
No servidor (FTP/SFTP ou Gerenciador de Arquivos), copie a pasta:
```
wp-content/plugins/flatsome-video-galeria/
```
para um local seguro fora de `plugins/` (ex.: `flatsome-video-galeria-backup-YYYYMMDD/`).

## 2. Atualize o JavaScript (`assets/fvg.js`)
Substitua o arquivo:
```
wp-content/plugins/flatsome-video-galeria/assets/fvg.js
```
pelo arquivo [assets/fvg.js](assets/fvg.js) desta pasta.

Principais pontos:
- Mantém 100% do comportamento atual para vídeos do YouTube/Vimeo (`<iframe>`).
- Quando `window.FVG_DATA.provider === "mp4"` (ou `embedUrl` termina em `.mp4`):
  - Exibe preview do vídeo (`#t=0.1`) com o mesmo botão de Play SVG na galeria e na miniatura.
  - Ao clicar, carrega `<video controls playsinline preload="auto">` nativo do HTML5.
  - Ao trocar de slide no Flickity, pausa e limpa o vídeo automaticamente.

## 3. Adicione o CSS complementar
Acrescente o conteúdo de [assets/fvg-mp4-extra.css](assets/fvg-mp4-extra.css) ao final do CSS do plugin (`assets/fvg.css` ou no CSS personalizado do tema).

## 4. Atualize o PHP do plugin (`flatsome-video-galeria.php`)
Inclua a função `fvg_parse_mp4_video_data()` de [snippet-php-mp4.php](snippet-php-mp4.php) e chame-a **antes** da checagem de YouTube/Vimeo na função que monta o array `window.FVG_DATA`:

```php
$mp4_data = fvg_parse_mp4_video_data($video_url, $product->get_id());
if ($mp4_data !== null) {
    return $mp4_data;
}
```

## 5. Limpe caches e teste em 1 produto
1. Se houver cache de CDN/minificação JS (ex.: WP Rocket, LiteSpeed, Cloudflare), limpe o cache e incremente a versão do `wp_enqueue_script('fvg-js', ...)` para que os visitantes baixem o novo `fvg.js`.
2. Teste primeiro com **1 SKU** da Choice pelo **Cadastro via API** marcando apenas **Vídeo da galeria (.mp4)**.
3. Confirme na página do produto:
   - O vídeo aparece como 2º slide e 2ª miniatura com ícone de play.
   - O vídeo toca com controles ao clicar e pausa ao voltar para a foto.
   - Um produto existente com YouTube continua abrindo normalmente.

## Observação sobre tamanho dos vídeos
A API da Choice informa limite de upload de **1 GB** por arquivo (`upload_limit = 1073741824`). Caso o proxy/CDN (Cloudflare/Nginx) na frente do WordPress tenha limite menor para requisições POST (ex.: 100 MB no plano gratuito do Cloudflare), os arquivos acima de 100 MB (no ZIP `Videos_Jokari_CIGAM.zip` há alguns entre 101 MB e 145,7 MB) podem receber HTTP 413 — se isso acontecer, o PRM mostra a recusa real e basta recomprimir esses arquivos em H.264 720p/1080p para ficarem abaixo do limite.
