"""Shared per-product image limit for digitalization and store workflows."""

MAX_PRODUCT_IMAGES = 50


def validate_product_image_count(count: int) -> None:
    if count > MAX_PRODUCT_IMAGES:
        raise ValueError(f"Limite de {MAX_PRODUCT_IMAGES} imagens por produto.")
