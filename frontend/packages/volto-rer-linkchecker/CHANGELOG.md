# Changelog

<!-- You should *NOT* be adding new change log entries to this file.
     You should create a file in the news directory instead.
     For helpful instructions, please see:
     https://6.docs.plone.org/contributing/index.html#contributing-change-log-label
-->

<!-- towncrier release notes start -->

## 1.1.3 (2026-12-14)

## 1.1.2 (2026-12-11)

### Feature

- Describe the `-4` outcome as a link to the editorial backend, which requires authentication and that visitors cannot open, and say how to fix it: an internal link or the public address. 

## 1.1.1 (2026-12-11)

### Feature

- Filter the report by the workflow state of the page (private, published, ...), shown next to its title, and describe the new outcome for links to contents visitors cannot see. 

## 1.1.0 (2026-10-27)

## 1.1.0-alpha.0 (2026-10-26)

### Feature

- Show the outcome of the links to a blacklisted domain (`-4`, "Domain not allowed in contents") among the links to fix. 

## 1.0.1 (2026-10-21)

## 1.0.0 (2026-10-20)

### Documentation

- Rewrite the README: what the add-on does, its requirements and how to install and use it. 

## 1.0.0-alpha.8 (2026-10-07)

### Feature

- Show the action to take on each link in a column of the report table, next to the outcome: the unfiltered report mixes links to fix, to update and to check, and the csv already had that column. 

## 1.0.0-alpha.7 (2026-10-05)

## 1.0.0-alpha.6 (2026-10-05)

## 1.0.0-alpha.5 (2026-10-05)

### Feature

- Reach the broken links report from the user menu of the toolbar instead of the site control panel, where the "Broken links" entry is gone. The link is shown only to the users the backend lists the `rer-linkchecker` user action for, and its label is that action's title, so it reads in the site's language. The back button of the report now leads to the site home rather than to the control panel, which an editor allowed to see the report may not be allowed into. 

## 1.0.0-alpha.4 (2026-10-05)

### Feature

- Rebuild the panel around the action an editor has to take, rather than around http status codes. The filter now offers "to fix", "to update" and "to check" instead of a dozen raw statuses, each with the count of links behind it; "to check" is a remainder rather than a list, so an outcome nobody classified is still reachable from a filter. Every outcome is spelled out in the editor's own language (521 and 526 had no description at all before, the standard http table not knowing them), the columns are named after what they hold — site content, link to check, outcome — and the page says when the list was generated and that the check runs daily. [#3](https://github.com/RegioneER/rer-linkchecker/issue/3)

## 1.0.0-alpha.3 (2026-09-16)

## 1.0.0-alpha.2 (2026-09-15)

## 1.0.0-alpha.1 (2026-09-15)

### Feature

- Add a "Broken links" control panel page that reads the report from the `@linkchecker` endpoint: a filterable, paginated table of the broken links found in site contents, plus a CSV download that honours the active filters. Since the check runs out of band (from cron), the page states when the list was generated and, when it needs refreshing, tells the reader to ask the site managers; a report that has never run is told apart from one that found nothing. [#1](https://github.com/RegioneER/rer-linkchecker/issue/1)

### Bugfix

- Make the broken links table readable at any width. It now has three columns instead of five — the link type travels with the link as a badge, and the status code carries its description inline — so the link is no longer squeezed into a quarter of the table by the page title. On a phone, where the table stacks into blocks, every cell keeps its own label instead of leaving a stray list of column names at the top, and the pagination wraps rather than pushing the page into a horizontal scroll. The CSV button's icon is lined up with its label. [#2](https://github.com/RegioneER/rer-linkchecker/issue/2)
