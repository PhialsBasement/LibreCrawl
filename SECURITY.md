Title: IDOR — Guest sessions can view and delete other guests' crawl data (missing ownership check)

Summary: The ownership check if user_id and crawl.get('user_id') != user_id on /api/crawls/<id>, /api/crawls/<id>/load, /api/crawls/<id>/delete, and /api/crawls/<id>/archive is bypassed whenever user_id is None, which is always true for guest sessions. Any guest can access or destroy any other guest's or anonymous session's crawl by incrementing the numeric crawl_id.

Steps to reproduce:

1.POST /api/guest-login (Session A). POST /api/start_crawl with any URL → note the returned crawl_id.
2.In a fresh session/browser (Session B), POST /api/guest-login.
3.GET /api/crawls/<that_id> → full crawl data returned, despite belonging to Session A.
4.DELETE /api/crawls/<that_id>/delete → returns success; Session A's data is deleted.

Impact: Any unauthenticated guest can read or permanently delete data belonging to other users (guest or anonymous registered sessions sharing user_id=None logic), by iterating small integer IDs.

Suggested fix:
python
if user_id:
    if crawl.get('user_id') != user_id:
        return unauthorized
else:
    if crawl.get('session_id') != session.get('session_id'):
        return unauthorized
