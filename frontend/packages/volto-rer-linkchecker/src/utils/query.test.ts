import { describe, expect, it } from 'vitest';
import {
  buildParams,
  buildQueryString,
  formatLastUpdate,
  pageToBStart,
  totalPages,
} from './query';

describe('buildParams', () => {
  it('leaves empty filters out instead of sending them empty', () => {
    expect(buildParams()).toEqual({});
    expect(buildParams({ status: [], linkType: '', bStart: 0 })).toEqual({});
  });

  it('keeps status an array, so it is sent as a repeated parameter', () => {
    // the endpoint reads ?status=404&status=-2, and superagent serializes an
    // array exactly that way
    expect(buildParams({ status: [404, -2] }).status).toEqual(['404', '-2']);
  });

  it('coerces status values coming from the select widget', () => {
    expect(buildParams({ status: ['404'] }).status).toEqual(['404']);
  });

  it('drops empty entries a cleared select leaves behind', () => {
    expect(buildParams({ status: ['404', '', null] }).status).toEqual(['404']);
  });

  it('maps linkType onto the type parameter', () => {
    expect(buildParams({ linkType: 'EXTERNAL' })).toEqual({
      type: 'EXTERNAL',
    });
  });

  it('sends review_state as an array, a single pick included', () => {
    expect(buildParams({ reviewState: 'private' })).toEqual({
      review_state: ['private'],
    });
    expect(buildParams({ reviewState: ['private', 'pending'] })).toEqual({
      review_state: ['private', 'pending'],
    });
  });

  it('leaves a cleared review_state out', () => {
    expect(buildParams({ reviewState: '' })).toEqual({});
    expect(buildParams({ reviewState: null })).toEqual({});
    expect(buildParams({ reviewState: [] })).toEqual({});
  });

  it('passes paging through', () => {
    expect(buildParams({ bStart: 50, bSize: 25 })).toEqual({
      b_start: 50,
      b_size: 25,
    });
  });
});

describe('buildQueryString', () => {
  it('repeats status and keeps the other filters', () => {
    const query = buildQueryString({
      status: [404, -2],
      linkType: 'INTERNAL',
    });
    expect(query).toBe('status=404&status=-2&type=INTERNAL');
  });

  it('carries the state filter, so the csv matches the table', () => {
    const query = buildQueryString({
      status: [404],
      reviewState: 'published',
    });
    expect(query).toBe('status=404&review_state=published');
  });

  it('is empty when nothing is filtered, so the url stays clean', () => {
    expect(buildQueryString()).toBe('');
    expect(buildQueryString({ status: [], linkType: '' })).toBe('');
  });

  it('encodes values', () => {
    expect(buildQueryString({ linkType: 'A B' })).toBe('type=A+B');
  });
});

describe('pageToBStart', () => {
  it('turns a zero-based page into an offset', () => {
    expect(pageToBStart(0, 25)).toBe(0);
    expect(pageToBStart(2, 25)).toBe(50);
  });

  it('never goes negative', () => {
    expect(pageToBStart(-1, 25)).toBe(0);
  });
});

describe('totalPages', () => {
  it('rounds up', () => {
    expect(totalPages(26, 25)).toBe(2);
    expect(totalPages(50, 25)).toBe(2);
  });

  it('is at least one page, so paging never breaks on an empty report', () => {
    expect(totalPages(0, 25)).toBe(1);
    expect(totalPages(10, 0)).toBe(1);
  });
});

describe('formatLastUpdate', () => {
  it('returns null when no check has ever run', () => {
    // the caller must tell this apart from "the last check found nothing"
    expect(formatLastUpdate(null)).toBeNull();
    expect(formatLastUpdate(undefined)).toBeNull();
  });

  it('returns null on an unparseable date rather than "Invalid Date"', () => {
    expect(formatLastUpdate('not a date')).toBeNull();
  });

  it('formats in the given locale, not as an iso string', () => {
    const formatted = formatLastUpdate('2026-07-30T15:04:12', 'it-IT');
    expect(formatted).not.toBeNull();
    expect(formatted?.date).toBe('30/07/2026');
    expect(formatted?.date).not.toContain('T');
  });

  it('keeps date and time apart, for a sentence that names them apart', () => {
    const formatted = formatLastUpdate('2026-07-30T15:04:12', 'it-IT');
    expect(formatted?.time).toBe('15:04');
    // the time is not repeated inside the date, nor the other way around
    expect(formatted?.date).not.toContain(':');
  });
});
