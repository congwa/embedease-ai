"use client"

import { cn } from "@/lib/utils"
import { useCallback, type ImgHTMLAttributes } from "react"

export type GeneratedImageLike = {
  base64?: string
  uint8Array?: Uint8Array
  mediaType?: string
}

export type ImageProps = GeneratedImageLike &
  Omit<ImgHTMLAttributes<HTMLImageElement>, "src"> & {
    alt: string
  }

function getImageSrc({
  base64,
  mediaType,
}: Pick<GeneratedImageLike, "base64" | "mediaType">) {
  if (base64 && mediaType) {
    return `data:${mediaType};base64,${base64}`
  }
  return undefined
}

export const Image = ({
  base64,
  uint8Array,
  mediaType = "image/png",
  className,
  alt,
  ...props
}: ImageProps) => {
  const base64Src = getImageSrc({ base64, mediaType })

  // 只为实际挂载的二进制图片申请地址，切换图片或卸载时由 React 调用清理函数。
  const attachBlob = useCallback((image: HTMLImageElement | null) => {
    if (!image || base64Src || !uint8Array || !mediaType) return
    const blob = new Blob([uint8Array as BlobPart], { type: mediaType })
    const url = URL.createObjectURL(blob)
    image.src = url
    return () => URL.revokeObjectURL(url)
  }, [base64Src, uint8Array, mediaType])

  if (!base64Src && (!uint8Array || !mediaType)) {
    return (
      <div
        aria-label={alt}
        role="img"
        className={cn(
          "h-auto max-w-full animate-pulse overflow-hidden rounded-md bg-gray-100 dark:bg-neutral-800",
          className
        )}
        {...props}
      />
    )
  }

  return (
    <img
      ref={attachBlob}
      src={base64Src}
      alt={alt}
      className={cn("h-auto max-w-full overflow-hidden rounded-md", className)}
      role="img"
      {...props}
    />
  )
}
