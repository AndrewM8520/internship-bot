"""The identity layer. If this is wrong, dedup stage 1 never fires and the
store accumulates one row per alert email per job.
"""

from urllib.parse import quote

from src.parsers.links import clean, content_id, native_id, unwrap


def _wrap(destination: str, token: str) -> str:
    """A per-send click tracker of the shape GradConnection/SendGrid use."""
    return f"https://click.gradconnection.com/CL0/{quote(destination, safe='')}/1/{token}"


class TestUnwrap:
    def test_query_param_redirect(self):
        target = "https://www.seek.com.au/job/84512345"
        url = f"https://email.seek.com.au/r?url={quote(target, safe='')}&eid=abc123"
        assert unwrap(url) == target

    def test_path_embedded_redirect(self):
        target = "https://au.gradconnection.com/employers/arup/jobs/arup-vacation-2027/"
        assert unwrap(_wrap(target, "0100019abc-token-0000")) == target

    def test_base64_embedded_redirect(self):
        import base64
        target = "https://www.linkedin.com/jobs/view/4012345678"
        blob = base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
        assert unwrap(f"https://www.linkedin.com/comm/e/{blob}") == target

    def test_undecodable_wrapper_is_returned_not_raised(self):
        opaque = "https://click.example.com/x/9Kd8sLm2Qp"
        assert unwrap(opaque) == opaque

    def test_plain_url_is_untouched(self):
        url = "https://www.seek.com.au/job/84512345"
        assert unwrap(url) == url

    def test_hop_cap_terminates(self):
        # Doubly-wrapped, plus a self-referential tail.
        inner = "https://www.seek.com.au/job/1"
        once = f"https://click.a.com/r?url={quote(inner, safe='')}"
        twice = f"https://click.b.com/r?url={quote(once, safe='')}"
        assert unwrap(twice) == inner


class TestClean:
    def test_strips_tracking_params_and_fragment(self):
        url = ("https://www.seek.com.au/job/84512345"
               "?utm_source=alert&utm_campaign=weekly&trk=xyz&type=standard#apply")
        assert clean(url) == "https://www.seek.com.au/job/84512345?type=standard"

    def test_keeps_the_id_bearing_param(self):
        url = "https://au.indeed.com/viewjob?jk=a1b2c3d4e5f6&utm_source=alert&from=email"
        assert clean(url) == "https://au.indeed.com/viewjob?jk=a1b2c3d4e5f6"

    def test_empty_in_empty_out(self):
        assert clean("") == ""


class TestNativeId:
    def test_seek(self):
        assert native_id("https://www.seek.com.au/job/84512345") == "84512345"

    def test_gradconnection_slug(self):
        url = "https://au.gradconnection.com/employers/arup/jobs/arup-vacation-2027/"
        assert native_id(url) == "arup-vacation-2027"

    def test_indeed_query_key(self):
        assert native_id("https://au.indeed.com/viewjob?jk=a1b2c3d4e5f6") == "a1b2c3d4e5f6"

    def test_linkedin(self):
        assert native_id("https://www.linkedin.com/jobs/view/4012345678") == "4012345678"

    def test_the_whole_point__same_job_two_sends_one_id(self):
        """Two alerts, two tracker tokens, one job. dedupe stage 1 depends on
        these collapsing to the same source_id."""
        target = "https://au.gradconnection.com/employers/arup/jobs/arup-vacation-2027/"
        monday = _wrap(target, "0100019aaaa-mondaytoken-0000")
        friday = _wrap(target, "0100019bbbb-fridaytoken-0000")

        assert monday != friday
        assert native_id(monday) == native_id(friday) == "arup-vacation-2027"

    def test_tracking_params_do_not_leak_into_the_id(self):
        a = native_id("https://www.seek.com.au/job/84512345?utm_campaign=mon&trk=1")
        b = native_id("https://www.seek.com.au/job/84512345?utm_campaign=fri&trk=2")
        assert a == b == "84512345"

    def test_falls_back_to_content_hash_when_url_is_opaque(self):
        got = native_id(
            "https://click.example.com/x/9Kd8sLm2Qp",
            source="gradconnection", company_norm="arup", title_norm="engineering intern",
        )
        assert got.startswith("h")
        assert got == content_id("gradconnection", "arup", "engineering intern")

    def test_content_hash_fallback_is_stable_across_sends(self):
        first = native_id("https://click.example.com/x/AAAA", source="prosple",
                          company_norm="cochlear", title_norm="mechatronics intern")
        second = native_id("https://click.example.com/x/ZZZZ", source="prosple",
                           company_norm="cochlear", title_norm="mechatronics intern")
        assert first == second

    def test_no_url_and_no_content_yields_nothing(self):
        assert native_id("", source="seek") == ""

    def test_unrecognised_host_falls_back_rather_than_inventing_an_id(self):
        got = native_id(
            "https://careers.cochlear.com/job-posting-12345",
            source="seek", company_norm="cochlear", title_norm="intern",
        )
        assert got == content_id("seek", "cochlear", "intern")
