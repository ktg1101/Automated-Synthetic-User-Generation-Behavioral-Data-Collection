<?php
/**
 * Plugin Name: Lab Bridge
 * Description: (1) Nhúng posthog-js vào WordPress để trình duyệt (Playwright) tracking như người dùng thật,
 *              (2) REST route cho n8n đọc danh sách user, (3) tắt gửi email thật.
 */

// ---- 0) Lab: không gửi email thật (container không có MTA) ----
add_filter('pre_wp_mail', '__return_true');

// ---- 1) PostHog JS snippet: trang public + trang đăng nhập/đăng ký ----
function lab_posthog_snippet() {
    $key = getenv('POSTHOG_PROJECT_API_KEY');
    if (!$key) {
        return;
    }
    $host = rtrim(getenv('POSTHOG_INGEST_HOST') ?: 'https://us.i.posthog.com', '/');
    $cfg  = wp_json_encode([
        'api_host'                  => $host,
        'person_profiles'           => 'always',
        'request_batching'          => false,   // gửi event ngay, dễ kiểm chứng
        'disable_session_recording' => true,
    ]);
    ?>
<script>
!function(t,e){var o,n,p,r;e.__SV||(window.posthog=e,e._i=[],e.init=function(i,s,a){function g(t,e){var o=e.split(".");2==o.length&&(t=t[o[0]],e=o[1]),t[e]=function(){t.push([e].concat(Array.prototype.slice.call(arguments,0)))}}(p=t.createElement("script")).type="text/javascript",p.crossOrigin="anonymous",p.async=!0,p.src=s.api_host.replace(".i.posthog.com","-assets.i.posthog.com")+"/static/array.js",(r=t.getElementsByTagName("script")[0]).parentNode.insertBefore(p,r);var u=e;for(void 0!==a?u=e[a]=[]:a="posthog",u.people=u.people||[],u.toString=function(t){var e="posthog";return"posthog"!==a&&(e+="."+a),t||(e+=" (stub)"),e},u.people.toString=function(){return u.toString(1)+".people (stub)"},o="capture identify alias people.set people.set_once set_config register register_once unregister opt_out_capturing has_opted_out_capturing opt_in_capturing reset isFeatureEnabled onFeatureFlags getFeatureFlag getFeatureFlagPayload reloadFeatureFlags group updateEarlyAccessFeatureEnrollment getEarlyAccessFeatures getActiveMatchingSurveys getSurveys onSessionId".split(" "),n=0;n<o.length;n++)g(u,o[n]);e._i.push([i,s,a])},e.__SV=1)}(document,window.posthog||[]);
posthog.init(<?php echo wp_json_encode($key); ?>, <?php echo $cfg; ?>);
</script>
    <?php
}
add_action('wp_head', 'lab_posthog_snippet');
add_action('login_head', 'lab_posthog_snippet');

// ---- 2) GET /?rest_route=/lab/v1/users  (header: X-Lab-Token) ----
add_action('rest_api_init', function () {
    register_rest_route('lab/v1', '/users', [
        'methods'             => 'GET',
        'permission_callback' => function (WP_REST_Request $req) {
            $token = getenv('WP_LAB_TOKEN');
            return $token && hash_equals($token, (string) $req->get_header('x-lab-token'));
        },
        'callback'            => function () {
            $users = [];
            foreach (get_users(['orderby' => 'ID', 'number' => -1]) as $u) {
                $users[] = [
                    'id'           => $u->ID,
                    'username'     => $u->user_login,
                    'email'        => $u->user_email,
                    'display_name' => $u->display_name,
                    'registered'   => $u->user_registered,
                    'roles'        => implode(',', $u->roles),
                ];
            }
            // Trả về object (không phải array) để n8n coi đây là 1 item duy nhất
            return ['count' => count($users), 'users' => $users];
        },
    ]);
});
