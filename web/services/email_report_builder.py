"""
Email report builder service - generates HTML audit reports.

Refactored from the 354-line send_exclusion_audit() God function
into a clean, testable, composable HTML builder.
"""
import logging
from html import escape as _esc
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class EmailReportBuilder:
    """
    Builds HTML email reports for scrape audits.

    Each section is built independently and can be tested in isolation.
    Sections include: auto-disabled districts, URL updates, scraper health,
    staleness alerts, job counts, exclusions, missing locations, aged-out jobs,
    and subscriber snapshots.
    """

    def __init__(self):
        self.sections: List[str] = []

    def add_auto_disabled_section(self, districts: List[str]) -> "EmailReportBuilder":
        """Add auto-disabled districts section."""
        if not districts:
            return self

        disabled_items = "".join(f"<li>{_esc(d)}</li>" for d in sorted(districts))
        html = (
            f"<h2 style='color:#c0392b;margin-top:32px;'>Auto-Disabled &mdash; "
            f"{len(districts)} District(s)</h2>"
            f"<p style='color:#666;'>These districts were automatically disabled after "
            f"5 consecutive scrape runs that returned 0 jobs. "
            f"To re-enable, set <code>active = TRUE</code> in the districts table.</p>"
            f"<ul>{disabled_items}</ul>"
        )
        self.sections.append(html)
        return self

    def add_url_updates_section(
        self,
        updates: List[Tuple[str, str, str]]
    ) -> "EmailReportBuilder":
        """Add URL redirect updates section."""
        if not updates:
            return self

        url_rows = ""
        for name, old_url, new_url in sorted(updates, key=lambda x: x[0]):
            url_rows += (
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{_esc(name)}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'><code>{_esc(old_url)}</code></td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'><code>{_esc(new_url)}</code></td>"
                f"</tr>"
            )

        html = (
            f"<h2 style='color:#2980b9;margin-top:32px;'>URL Updates &mdash; "
            f"{len(updates)} Redirect(s) Detected</h2>"
            f"<p style='color:#666;'>These district URLs were automatically updated after "
            f"detecting a redirect or fallback endpoint.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Old URL</th>"
            f"<th style='padding:8px;text-align:left;'>New URL</th>"
            f"</tr>"
            f"{url_rows}"
            f"</table>"
        )
        self.sections.append(html)
        return self

    def add_zero_jobs_section(self, districts: List[str]) -> "EmailReportBuilder":
        """Add scraper health section for districts returning 0 jobs."""
        if not districts:
            return self

        district_items = "".join(f"<li>{_esc(d)}</li>" for d in sorted(districts))
        html = (
            f"<h2 style='color:#c0392b;margin-top:32px;'>Scraper Health &mdash; "
            f"{len(districts)} Districts Returned 0 Jobs</h2>"
            f"<p style='color:#666;'>These districts returned zero job listings. "
            f"The scraper URL may have changed or the site may be down.</p>"
            f"<ul>{district_items}</ul>"
        )
        self.sections.append(html)
        return self

    def add_silent_exclusion_section(
        self,
        districts: List[Tuple[str, int, int]]
    ) -> "EmailReportBuilder":
        """Add alert section for districts where >40% of listings fail categorization.

        This usually means a title format drift the patterns haven't caught up with.
        """
        if not districts:
            return self

        rows = ""
        for name, uncat, total in sorted(districts, key=lambda x: -x[1]):
            pct = round(uncat / total * 100) if total else 0
            rows += (
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{_esc(name)}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{uncat}/{total}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;color:#c0392b;'>{pct}%</td>"
                f"</tr>"
            )

        html = (
            f"<h2 style='color:#c0392b;margin-top:32px;'>Silent Exclusions &mdash; "
            f"{len(districts)} District(s) With High Uncategorized Rate</h2>"
            f"<p style='color:#666;'>These districts are scraping fine but most listings "
            f"fall into 'no category match'. This usually means the district changed their "
            f"title format — patterns in <code>config/job_titles.txt</code> need updating.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Uncategorized</th>"
            f"<th style='padding:8px;text-align:left;'>Rate</th>"
            f"</tr>"
            f"{rows}"
            f"</table>"
        )
        self.sections.append(html)
        return self

    def add_missing_location_anomaly_section(
        self,
        districts: List[Tuple[str, int, int]]
    ) -> "EmailReportBuilder":
        """Add alert section for districts where >40% of listings have no location.

        Catches scraper drift in location-extraction logic.
        """
        if not districts:
            return self

        rows = ""
        for name, missing, total in sorted(districts, key=lambda x: -x[1]):
            pct = round(missing / total * 100) if total else 0
            rows += (
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{_esc(name)}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{missing}/{total}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;color:#c0392b;'>{pct}%</td>"
                f"</tr>"
            )

        html = (
            f"<h2 style='color:#c0392b;margin-top:32px;'>Missing Location Anomaly &mdash; "
            f"{len(districts)} District(s) With Location Drift</h2>"
            f"<p style='color:#666;'>These districts have more than 40% of listings with "
            f"no location — scraper location-extraction may be broken.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Missing</th>"
            f"<th style='padding:8px;text-align:left;'>Rate</th>"
            f"</tr>"
            f"{rows}"
            f"</table>"
        )
        self.sections.append(html)
        return self

    def add_staleness_section(
        self,
        stale: List[Tuple[str, int, int]]
    ) -> "EmailReportBuilder":
        """Add staleness alert section for large job count drops."""
        if not stale:
            return self

        stale_rows = ""
        for name, prev, curr in sorted(stale, key=lambda x: x[0]):
            pct = round((1 - curr / prev) * 100) if prev else 0
            stale_rows += (
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{_esc(name)}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{prev}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{curr}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;color:#c0392b;'>-{pct}%</td>"
                f"</tr>"
            )

        html = (
            f"<h2 style='color:#e67e22;margin-top:32px;'>Staleness Alert &mdash; "
            f"{len(stale)} Districts With Large Drop</h2>"
            f"<p style='color:#666;'>These districts returned significantly fewer jobs than "
            f"the previous run (&gt;50% decrease). Pagination may be broken or the site may have changed.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Previous</th>"
            f"<th style='padding:8px;text-align:left;'>Current</th>"
            f"<th style='padding:8px;text-align:left;'>Change</th>"
            f"</tr>"
            f"{stale_rows}"
            f"</table>"
        )
        self.sections.append(html)
        return self

    def add_health_dashboard_section(
        self,
        district_job_counts: Dict[str, int],
        district_scrapers: Dict[str, str],
        prev_counts: Dict[str, int],
        zero_job_districts: List[str],
        stale_districts: List[Tuple[str, int, int]],
        auto_disabled_districts: List[str],
    ) -> "EmailReportBuilder":
        """Add per-district health dashboard with color-coded status."""
        if not district_job_counts:
            return self

        zero_set = set(zero_job_districts or [])
        stale_names = {s[0] for s in (stale_districts or [])}
        disabled_set = set(auto_disabled_districts or [])
        total = sum(district_job_counts.values())

        green_count = 0
        yellow_count = 0
        red_count = 0
        summary_rows = ""

        for name in sorted(district_job_counts.keys()):
            count = district_job_counts[name]
            scraper = district_scrapers.get(name, "unknown")
            prev = prev_counts.get(name)

            # Determine health status
            if name in disabled_set:
                flag = "\U0001F534"  # red circle
                status = "Auto-disabled"
                row_bg = "#fde8e8"
                red_count += 1
            elif count == 0:
                flag = "\U0001F534"  # red circle
                status = "0 jobs"
                row_bg = "#fde8e8"
                red_count += 1
            elif name in stale_names:
                flag = "\U0001F7E1"  # yellow circle
                pct = round((1 - count / prev) * 100) if prev else 0
                status = f"{count} jobs (-{pct}%)"
                row_bg = "#fef9e7"
                yellow_count += 1
            else:
                flag = "\U0001F7E2"  # green circle
                change = ""
                if prev is not None and prev > 0:
                    diff = count - prev
                    if diff != 0:
                        sign = "+" if diff > 0 else ""
                        change = f" ({sign}{diff})"
                status = f"{count} jobs{change}"
                row_bg = "#e8f8e8"
                green_count += 1

            summary_rows += (
                f"<tr style='background:{row_bg};'>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #e0e0e0;font-size:16px;width:30px;'>{flag}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #e0e0e0;font-weight:600;'>{_esc(name)}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #e0e0e0;color:#666;'>{_esc(scraper)}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #e0e0e0;'>{_esc(status)}</td>"
                f"</tr>"
            )

        header_flags = (
            f"\U0001F7E2 {green_count} healthy"
            + (f" &nbsp; \U0001F7E1 {yellow_count} warning" if yellow_count else "")
            + (f" &nbsp; \U0001F534 {red_count} down" if red_count else "")
        )

        html = (
            f"<h2 style='color:#1e3a5f;margin-top:32px;'>Scraper Health &mdash; {total} Total Jobs</h2>"
            f"<p style='color:#555;font-size:0.95rem;'>{header_flags}</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;width:30px;'></th>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Platform</th>"
            f"<th style='padding:8px;text-align:left;'>Status</th>"
            f"</tr>"
            f"{summary_rows}"
            f"</table>"
        )
        self.sections.append(html)
        return self

    def add_exclusion_section(
        self,
        excluded_jobs: List[Tuple[str, str, str]]
    ) -> "EmailReportBuilder":
        """Add exclusion audit section."""
        if not excluded_jobs:
            return self

        rows_html = ""
        for title, district, term in sorted(excluded_jobs, key=lambda x: x[1]):
            rows_html += (
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{_esc(title)}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{_esc(district)}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'><code>{_esc(term)}</code></td>"
                f"</tr>"
            )

        html = (
            f"<h2 style='color:#1e3a5f;'>Exclusion Audit &mdash; {len(excluded_jobs)} Jobs Excluded</h2>"
            f"<p style='color:#666;'>The following jobs were excluded during the latest scrape. "
            f"Review this list to catch any accidental exclusions.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>Title</th>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Excluded By</th>"
            f"</tr>"
            f"{rows_html}"
            f"</table>"
        )
        self.sections.append(html)
        return self

    def add_missing_locations_section(
        self,
        missing_jobs: List[Tuple[str, str]]
    ) -> "EmailReportBuilder":
        """Add missing locations section."""
        if not missing_jobs:
            return self

        missing_rows = ""
        for title, district in sorted(missing_jobs, key=lambda x: x[1]):
            missing_rows += (
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{_esc(title)}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #eee;'>{_esc(district)}</td>"
                f"</tr>"
            )

        html = (
            f"<h2 style='color:#1e3a5f;margin-top:32px;'>Missing Locations &mdash; {len(missing_jobs)} Jobs</h2>"
            f"<p style='color:#666;'>These jobs had no location/school extracted from the source.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>Title</th>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"</tr>"
            f"{missing_rows}"
            f"</table>"
        )
        self.sections.append(html)
        return self

    def add_aged_out_section(self, aged_out_jobs: List[Dict]) -> "EmailReportBuilder":
        """Add aged-out jobs section (>90 days old)."""
        if not aged_out_jobs:
            return self

        # Group by district for readability
        by_district: Dict[str, List[Dict]] = {}
        for j in aged_out_jobs:
            by_district.setdefault(j["district"], []).append(j)

        aged_rows = ""
        for district in sorted(by_district.keys()):
            for j in by_district[district]:
                aged_rows += (
                    f"<tr>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{_esc(j['title'])}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{_esc(district)}</td>"
                    f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{_esc(str(j['date']))}</td>"
                    f"</tr>"
                )

        html = (
            f"<h2 style='color:#7f8c8d;margin-top:32px;'>Aged Out &mdash; "
            f"{len(aged_out_jobs)} Job(s) Hidden (>90 Days)</h2>"
            f"<p style='color:#666;'>These jobs are older than 90 days and no longer visible on the site. "
            f"They remain in the database and will reappear if reposted.</p>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>Title</th>"
            f"<th style='padding:8px;text-align:left;'>District</th>"
            f"<th style='padding:8px;text-align:left;'>Posted</th>"
            f"</tr>"
            f"{aged_rows}"
            f"</table>"
        )
        self.sections.append(html)
        return self

    def add_subscribers_section(self, subscribers: List[Dict]) -> "EmailReportBuilder":
        """Add subscriber snapshot section."""
        if not subscribers:
            return self

        sub_rows = ""
        for s in subscribers:
            email = s.get("email", "")
            freq = s.get("frequency", "daily")
            created = str(s.get("created_at", ""))[:10]
            sub_rows += (
                f"<tr>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{_esc(email)}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{_esc(freq)}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{_esc(created)}</td>"
                f"</tr>"
            )

        html = (
            f"<h2 style='color:#2c3e50;margin-top:32px;'>Subscriber Snapshot &mdash; "
            f"{len(subscribers)} Active</h2>"
            f"<table style='border-collapse:collapse;width:100%;'>"
            f"<tr style='background:#f5f5f5;'>"
            f"<th style='padding:8px;text-align:left;'>Email</th>"
            f"<th style='padding:8px;text-align:left;'>Frequency</th>"
            f"<th style='padding:8px;text-align:left;'>Since</th>"
            f"</tr>"
            f"{sub_rows}"
            f"</table>"
        )
        self.sections.append(html)
        return self

    def build(self) -> str:
        """Build final HTML email body from all sections."""
        if not self.sections:
            return ""

        return (
            f"<html><body style='font-family:Arial,sans-serif;color:#333;max-width:800px;margin:0 auto;'>"
            f"{''.join(self.sections)}"
            f"</body></html>"
        )

    def build_subject(
        self,
        auto_disabled: List[str],
        url_updated: List[Tuple[str, str, str]],
        zero_jobs: List[str],
        stale: List[Tuple[str, int, int]],
        excluded: List[Tuple[str, str, str]],
        missing_locs: List[Tuple[str, str]],
        aged_out: List[Dict],
    ) -> str:
        """Build dynamic subject line based on what's in the report."""
        subject_parts = []

        if auto_disabled:
            subject_parts.append(f"{len(auto_disabled)} auto-disabled")
        if url_updated:
            subject_parts.append(f"{len(url_updated)} URL updated")
        if zero_jobs:
            subject_parts.append(f"{len(zero_jobs)} scrapers down")
        if stale:
            subject_parts.append(f"{len(stale)} stale")
        if excluded:
            subject_parts.append(f"{len(excluded)} excluded")
        if missing_locs:
            subject_parts.append(f"{len(missing_locs)} missing location")
        if aged_out:
            subject_parts.append(f"{len(aged_out)} aged out")

        if not subject_parts:
            return "OneBoard - Scrape Audit (All Clear)"

        return f"OneBoard - Scrape Audit ({', '.join(subject_parts)})"
