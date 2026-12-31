package com.bmsmonitor.companion;

import java.io.UnsupportedEncodingException;
import java.net.URI;
import java.net.URISyntaxException;
import java.net.URLDecoder;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * Decides where an alert's "Open in BookMyShow" link should go. Plain Java (no Android types)
 * so it can be unit tested on a desktop JVM.
 *
 * Alert links look like: bmsmon://open?seat=<seat-layout URL>&show=<showtimes URL>
 * Order of preference:
 *   1. exact seat layout in the BookMyShow app
 *   2. showtimes page in the BookMyShow app (exact link unavailable or not handled)
 *   3. seat layout / showtimes page in the browser (app missing)
 *   4. BookMyShow app home screen
 * Only bookmyshow.com URLs are ever opened, because anyone who knows the ntfy topic can post to it.
 */
public final class LinkRouter {
    public static final String BMS_PACKAGE = "com.bt.bms";

    /** Lets plan() ask Android questions without depending on Android classes (testable on a PC). */
    public interface Resolver {
        /** Is the BookMyShow app installed? */
        boolean appInstalled();

        /** Would the BookMyShow app accept this URL? */
        boolean appHandles(String url);
    }

    /** One place to try opening: a URL, optionally forced into a specific app. */
    public static final class Target {
        public final String url;      // null = launch the app's home screen
        public final String pkg;      // null = let Android pick (browser / verified app link)
        public final String reason;

        Target(String url, String pkg, String reason) {
            this.url = url;
            this.pkg = pkg;
            this.reason = reason;
        }

        @Override
        public String toString() {
            return reason + " -> " + (pkg == null ? "any" : pkg) + " " + url;
        }
    }

    private LinkRouter() {
    }

    /** True only for http(s) links on bookmyshow.com or its subdomains (look-alike hosts rejected). */
    public static boolean isBmsUrl(String url) {
        if (url == null || url.isEmpty()) return false;
        try {
            URI u = new URI(url);
            String scheme = u.getScheme();
            String host = u.getHost();
            if (scheme == null || host == null) return false;
            scheme = scheme.toLowerCase();
            host = host.toLowerCase();
            return (scheme.equals("https") || scheme.equals("http"))
                    && (host.equals("bookmyshow.com") || host.endsWith(".bookmyshow.com"));
        } catch (URISyntaxException e) {
            return false;
        }
    }

    /** Is this an exact seat-layout link? */
    public static boolean isSeatLayout(String url) {
        return isBmsUrl(url) && url.contains("/seat-layout/");
    }

    /** Query parameters of a bmsmon://open?... link, percent-decoded. */
    public static Map<String, String> parseQuery(String link) {
        Map<String, String> out = new HashMap<>();
        if (link == null) return out;
        int q = link.indexOf('?');
        if (q < 0) return out;
        String query = link.substring(q + 1);
        int hash = query.indexOf('#');
        if (hash >= 0) query = query.substring(0, hash);
        for (String pair : query.split("&")) {
            if (pair.isEmpty()) continue;
            int eq = pair.indexOf('=');
            String k = eq < 0 ? pair : pair.substring(0, eq);
            String v = eq < 0 ? "" : pair.substring(eq + 1);
            try {
                out.put(URLDecoder.decode(k, "UTF-8"), URLDecoder.decode(v, "UTF-8"));
            } catch (UnsupportedEncodingException | IllegalArgumentException ignored) {
                // skip malformed parameters
            }
        }
        return out;
    }

    /** The ordered list of places to try for an alert (see the class comment for the order). */
    public static List<Target> plan(String seatUrl, String showUrl, Resolver resolver) {
        String seat = isBmsUrl(seatUrl) ? seatUrl : null;
        String show = isBmsUrl(showUrl) ? showUrl : null;
        List<Target> out = new ArrayList<>();
        boolean installed = resolver.appInstalled();
        if (installed) {
            if (seat != null && resolver.appHandles(seat)) {
                out.add(new Target(seat, BMS_PACKAGE, "Opening the seat layout in BookMyShow"));
            }
            if (show != null && resolver.appHandles(show)) {
                out.add(new Target(show, BMS_PACKAGE, seat == null
                        ? "Opening the showtimes page in BookMyShow"
                        : "Exact seat link unavailable in the app; opening the showtimes page"));
            }
        }
        if (seat != null) out.add(new Target(seat, null, "Opening the seat layout"));
        if (show != null) out.add(new Target(show, null, "Opening the showtimes page"));
        if (installed) out.add(new Target(null, BMS_PACKAGE, "Opening BookMyShow"));
        return out;
    }
}
