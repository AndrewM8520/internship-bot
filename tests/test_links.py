"""The identity layer. If this is wrong, dedup stage 1 never fires and the
store accumulates one row per alert email per job.
"""

import base64
from urllib.parse import quote

from src.parsers.links import (
    _looks_like_wrapper,
    clean,
    content_id,
    native_id,
    unwrap,
)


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


class TestCustomerIoWrapper:
    """Prosple's whole alert is built out of these.

    The payload is base64'd JSON rather than a base64'd URL, which the
    original _try_base64 rejected -- so the wrapper was stored verbatim,
    `email_id` (the SUBSCRIBER's id) and all.
    """

    #: Shaped like the real thing; the email_id is invented. A genuine one is
    #: the subscriber's own id -- the very value this test asserts must never
    #: escape -- so it does not belong in a committed file either.
    PAYLOAD = (
        '{"email_id":"EXAMPLEsubscriberIDnotarealone=",'
        '"href":"https://au.prosple.com/graduate-employers/rheinmetall'
        '/jobs-internships/mechanical-engineering-summer-internship-0'
        '?_j_id=496297&utm_campaign=behavioral_38",'
        '"internal":"ffdd0842f345d4b279"}'
    )

    def _wrapped(self, payload=None):
        encoded = base64.urlsafe_b64encode(
            (payload or self.PAYLOAD).encode()
        ).rstrip(b"=").decode()
        return f"https://e.customeriomail.com/e/c/{encoded}/96749f117947c0dfd2004be1"

    def test_unwraps_to_the_job_url(self):
        assert unwrap(self._wrapped()).startswith(
            "https://au.prosple.com/graduate-employers/rheinmetall/jobs-internships/"
        )

    def test_the_subscriber_id_never_survives_cleaning(self):
        cleaned = clean(self._wrapped())
        assert "EXAMPLEsubscriberID" not in cleaned
        assert "email_id" not in cleaned
        assert "customeriomail" not in cleaned

    def test_the_slug_becomes_the_native_id(self):
        assert native_id(self._wrapped()) == "mechanical-engineering-summer-internship-0"

    def test_padding_garbage_after_the_object_does_not_defeat_it(self):
        """base64 padding leaves trailing bytes, so json.loads raises
        "Extra data" -- raw_decode reads the first object and stops."""
        assert unwrap(self._wrapped(self.PAYLOAD + "\x00\x00")).startswith(
            "https://au.prosple.com/"
        )

    def test_a_payload_with_no_href_is_left_alone(self):
        wrapped = self._wrapped('{"email_id":"abc","internal":"def"}')
        assert unwrap(wrapped) == wrapped


class TestWrapperHostDetection:
    def test_a_real_host_ending_in_e_is_not_a_wrapper(self):
        """`au.prospl(e.)com` matched the old "e." substring hint, so every
        unwrapped Prosple destination was treated as a tracker and no id was
        ever extracted from one."""
        assert not _looks_like_wrapper("au.prosple.com")

    def test_real_trackers_are_still_wrappers(self):
        for host in ("e.customeriomail.com", "click.gradconnection.com",
                     "engage.indeed.com", "email.example.com"):
            assert _looks_like_wrapper(host), host

    def test_identity_hosts_are_not_wrappers(self):
        for host in ("au.indeed.com", "www.linkedin.com", "www.seek.com.au"):
            assert not _looks_like_wrapper(host), host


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


    def test_a_decoded_query_value_is_quoted_again(self):
        """parse_qsl decodes; joined back raw, a space reached the URL."""
        assert clean("https://au.indeed.com/jobs?q=Production+Operator+%26+Co") == (
            "https://au.indeed.com/jobs?q=Production%20Operator%20%26%20Co"
        )

    def test_a_plain_query_value_is_unchanged(self):
        url = "https://au.prosple.com/graduate-employers/x/jobs-internships/y?_j_id=556261"
        assert clean(url) == url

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


class TestSiteScopedTrackingParams:
    """Adzuna's /land/ad/ redirect carries `se` and `v`, which change on every
    fetch: 226 stored urls had them on 2026-09-19 and they showed in the
    digest. Scoped to the host, because `v` is an id elsewhere."""

    def test_adzuna_se_and_v_are_stripped(self):
        from src.parsers.links import clean

        assert clean(
            "https://www.adzuna.com.au/land/ad/5889056950"
            "?se=asTNts2z8RGSI57gYuD12g&v=131A1CD4AFCF"
        ) == "https://www.adzuna.com.au/land/ad/5889056950"

    def test_v_survives_everywhere_else(self):
        from src.parsers.links import clean

        assert clean("https://www.youtube.com/watch?v=abc123") == \
            "https://www.youtube.com/watch?v=abc123"
