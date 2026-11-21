import type { ArticleCard } from "../api/catalog"
import { formatDateTime, formatTime } from "../lib/dates"
import { Link } from "../lib/router"
import { httpsImage, LeadImage } from "./LeadImage"

// Typography-first story. The publisher's lead image is shown only when the API
// returns one (never a stock or placeholder picture). Only fields the API
// returns are shown: publisher, publish time, title, and labels when any. `summary_preview` is
// deliberately not rendered: the card carries no generator identity, so a
// simulated (fixture) preview could not be told apart from a real model's
// before the article is opened. It returns once the API provides provenance.

type Props = {
  readonly article: ArticleCard
  /** Inside a day section the date is in the heading: show only the time. */
  readonly timeOnly: boolean
  readonly headingLevel: 2 | 3
}

export const ArticleItem = ({ article, timeOnly, headingLevel }: Props) => {
  const Heading = headingLevel === 2 ? "h2" : "h3"
  const labels = [...article.topics.map((t) => t.name), ...article.locations.map((l) => l.name)]
  const title = article.title.trim() === "" ? "(Bài không có tiêu đề)" : article.title
  const time = timeOnly ? formatTime(article.published_at) : null
  const image = httpsImage(article.lead_image_url)
  return (
    <article
      className={image === null ? "story" : "story has-image"}
      data-article-id={article.article_id}
    >
      <LeadImage url={image} variant="thumb" />
      <Heading className="story-title">
        {/* Title is clamped visually on small screens; the link text stays complete. */}
        <Link className="story-link" to={`/articles/${article.article_id}`}>
          {title}
        </Link>
      </Heading>
      <p className="meta-line story-meta">
        <span className="source-name">{article.source.name}</span>
        <time dateTime={article.published_at ?? undefined}>
          {article.published_at === null
            ? "Chưa rõ giờ đăng"
            : (time ?? formatDateTime(article.published_at))}
        </time>
      </p>
      {labels.length > 0 ? (
        <ul className="label-row" aria-label="Nhãn">
          {labels.map((label) => (
            <li key={label}>{label}</li>
          ))}
        </ul>
      ) : null}
    </article>
  )
}
