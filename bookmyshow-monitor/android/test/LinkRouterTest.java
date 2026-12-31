import com.bmsmonitor.companion.LinkRouter;

import java.util.List;
import java.util.Map;

/** Plain-JVM tests for LinkRouter (run by build_apk.ps1; no Android device needed). */
public class LinkRouterTest {
    private static int failures = 0;

    /** Print PASS/FAIL for one assertion and count failures. */
    static void check(boolean ok, String what) {
        System.out.println((ok ? "PASS " : "FAIL ") + what);
        if (!ok) failures++;
    }

    /** A fake Resolver: pretend the app is/isn't installed and does/doesn't accept seat/showtimes links. */
    static LinkRouter.Resolver resolver(final boolean installed, final boolean handlesSeat, final boolean handlesShow) {
        return new LinkRouter.Resolver() {
            public boolean appInstalled() { return installed; }
            public boolean appHandles(String url) { return url.contains("/seat-layout/") ? handlesSeat : handlesShow; }
        };
    }

    public static void main(String[] args) {
        String seat = "https://in.bookmyshow.com/movies/hyderabad/seat-layout/ET00491771/PRHN/260773/20261231";
        String show = "https://in.bookmyshow.com/movies/hyderabad/dune-part-three/buytickets/ET00491771/20261231";
        String link = "bmsmon://open?seat=https%3A%2F%2Fin.bookmyshow.com%2Fmovies%2Fhyderabad%2Fseat-layout%2FET00491771%2FPRHN%2F260773%2F20261231"
                + "&show=https%3A%2F%2Fin.bookmyshow.com%2Fmovies%2Fhyderabad%2Fdune-part-three%2Fbuytickets%2FET00491771%2F20261231";

        Map<String, String> q = LinkRouter.parseQuery(link);
        check(seat.equals(q.get("seat")) && show.equals(q.get("show")), "alert link decodes to the seat and showtimes URLs");

        List<LinkRouter.Target> p = LinkRouter.plan(q.get("seat"), q.get("show"), resolver(true, true, true));
        check(p.get(0).url.equals(seat) && LinkRouter.BMS_PACKAGE.equals(p.get(0).pkg), "app installed: exact seat layout in the app first");
        check(p.get(1).url.equals(show) && LinkRouter.BMS_PACKAGE.equals(p.get(1).pkg), "then the showtimes page in the app");

        p = LinkRouter.plan(null, show, resolver(true, true, true));
        check(p.get(0).url.equals(show) && LinkRouter.BMS_PACKAGE.equals(p.get(0).pkg), "no exact link: showtimes page in the app");

        p = LinkRouter.plan(seat, show, resolver(true, false, true));
        check(p.get(0).url.equals(show) && LinkRouter.BMS_PACKAGE.equals(p.get(0).pkg), "app can't take the seat link: showtimes page in the app");

        p = LinkRouter.plan(seat, show, resolver(false, false, false));
        check(p.get(0).url.equals(seat) && p.get(0).pkg == null && p.size() == 2, "app missing: seat layout in the browser, then showtimes");

        p = LinkRouter.plan("https://evil.example.com/seat-layout/x", "javascript:alert(1)", resolver(true, true, true));
        check(p.size() == 1 && p.get(0).url == null, "non-BookMyShow URLs are never opened");

        check(LinkRouter.isBmsUrl("https://in.bookmyshow.com/x") && !LinkRouter.isBmsUrl("https://bookmyshow.com.evil.io/x"),
                "host check rejects look-alike domains");

        if (failures > 0) {
            System.out.println(failures + " test(s) failed");
            System.exit(1);
        }
        System.out.println("All LinkRouter tests passed");
    }
}
