import { useState } from "react"

// Publisher's lead image, loaded straight from the publisher CDN (the API
// returns the URL only; nothing is proxied, stored or substituted). The frame
// has a fixed aspect ratio so the feed never shifts while images load, and a
// CDN failure keeps the frame with a plain note instead of a stand-in picture.
// Only HTTPS URLs are rendered; the referrer is withheld from the CDN.

type Props = {
  readonly url: string | null
  readonly variant: "thumb" | "hero"
  /** Shown under the hero image as the credit line. */
  readonly credit?: string
}

/** The URL when it is a valid HTTPS URL, else null (nothing is rendered). */
export const httpsImage = (value: string | null): string | null => {
  if (value === null) return null
  try {
    return new URL(value).protocol === "https:" ? value : null
  } catch {
    return null
  }
}

export const LeadImage = ({ url, variant, credit }: Props) => {
  const [failed, setFailed] = useState(false)
  const src = httpsImage(url)
  if (src === null) return null
  const frame = (
    <div className={`lead-image lead-image-${variant}`} data-state={failed ? "failed" : "ok"}>
      {failed ? (
        <span className="lead-image-fallback">Không tải được ảnh</span>
      ) : (
        // Decorative next to the title; its content is not described by the API.
        <img
          src={src}
          alt=""
          loading="lazy"
          decoding="async"
          referrerPolicy="no-referrer"
          width={variant === "hero" ? 1200 : 160}
          height={variant === "hero" ? 675 : 120}
          onError={() => setFailed(true)}
        />
      )}
    </div>
  )
  if (variant !== "hero") return frame
  return (
    <figure className="lead-figure">
      {frame}
      {credit === undefined ? null : <figcaption className="lead-credit">Ảnh: {credit}</figcaption>}
    </figure>
  )
}
