/**
 * Query building for the @linkchecker endpoints.
 *
 * Kept apart from the component so the filter and paging rules can be tested
 * without a DOM or a redux store.
 */

export type ReportQuery = {
  /** statuses to keep; the endpoint takes the parameter repeated */
  status?: Array<string | number> | null;
  /** 'INTERNAL' | 'EXTERNAL', or empty for both */
  linkType?: string | null;
  /** workflow states of the page the link sits on, or empty for any */
  reviewState?: string | string[] | null;
  bStart?: number;
  bSize?: number;
};

export type ReportParams = {
  status?: string[];
  type?: string;
  review_state?: string[];
  b_start?: number;
  b_size?: number;
};

/**
 * Filters and paging as a params object.
 *
 * Empty filters are left out rather than sent empty, so the request stays the
 * plain "give me everything" one the endpoint answers fastest. `status` stays
 * an array: superagent serializes arrays as a repeated key, which is the shape
 * the endpoint expects.
 */
export function buildParams({
  status,
  linkType,
  reviewState,
  bStart,
  bSize,
}: ReportQuery = {}): ReportParams {
  const params: ReportParams = {};
  const statuses = (status ?? [])
    .filter((value) => value !== null && value !== undefined && value !== '')
    .map(String);
  if (statuses.length) {
    params.status = statuses;
  }
  if (linkType) {
    params.type = linkType;
  }
  // an array like status, repeated on the wire: a single pick is just the
  // one-element case
  const reviewStates = (
    Array.isArray(reviewState) ? reviewState : [reviewState]
  ).filter((value): value is string => Boolean(value));
  if (reviewStates.length) {
    params.review_state = reviewStates;
  }
  if (bStart) {
    // omitted when 0: the endpoint already starts from the beginning
    params.b_start = bStart;
  }
  if (bSize) {
    params.b_size = bSize;
  }
  return params;
}

/**
 * The same filters as a query string, for the csv download.
 *
 * The download cannot go through the redux/superagent pipeline (it needs the
 * raw bytes and an Authorization header), so it builds its own URL from the
 * very same params, and whoever downloads gets exactly the rows they filtered.
 */
export function buildQueryString(query: ReportQuery = {}): string {
  const params = buildParams(query);
  const search = new URLSearchParams();
  (params.status ?? []).forEach((value) => search.append('status', value));
  if (params.type) {
    search.append('type', params.type);
  }
  (params.review_state ?? []).forEach((value) =>
    search.append('review_state', value),
  );
  if (params.b_start) {
    search.append('b_start', String(params.b_start));
  }
  if (params.b_size) {
    search.append('b_size', String(params.b_size));
  }
  return search.toString();
}

/** Zero-based page index -> the b_start the endpoint wants. */
export function pageToBStart(page: number, pageSize: number): number {
  return Math.max(0, page) * pageSize;
}

/** Total number of pages for a result set, at least 1 so paging never breaks. */
export function totalPages(itemsTotal: number, pageSize: number): number {
  if (!pageSize) {
    return 1;
  }
  return Math.max(1, Math.ceil(itemsTotal / pageSize));
}

/**
 * The report is generated out of band, so its age is shown to the reader.
 * Formatted in the user's locale: an ISO string is not what a reader wants.
 * Returns null when no check has ever run, which the caller must tell apart
 * from "the last check found nothing".
 *
 * Date and time come back apart, because the sentence that carries them names
 * them apart and is no place to be splitting a formatted string.
 */
export function formatLastUpdate(
  isoDate: string | null | undefined,
  locale?: string,
): { date: string; time: string } | null {
  if (!isoDate) {
    return null;
  }
  const date = new Date(isoDate);
  if (Number.isNaN(date.getTime())) {
    return null;
  }
  return {
    date: date.toLocaleDateString(locale),
    time: date.toLocaleTimeString(locale, {
      hour: '2-digit',
      minute: '2-digit',
    }),
  };
}
