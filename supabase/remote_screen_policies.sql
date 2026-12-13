-- Remote Screen: lock the signaling channel to your own account.
-- Paste this into Supabase > SQL Editor and click Run.
--
-- Each signed-in user may only join and send on the channel named
-- "screen:<their user id>", so nobody else can reach your computer.

drop policy if exists "remote screen: join own channel" on realtime.messages;
drop policy if exists "remote screen: send on own channel" on realtime.messages;

create policy "remote screen: join own channel"
on realtime.messages
for select
to authenticated
using (
  realtime.messages.extension in ('broadcast', 'presence')
  and (select realtime.topic()) = 'screen:' || (select auth.uid())::text
);

create policy "remote screen: send on own channel"
on realtime.messages
for insert
to authenticated
with check (
  realtime.messages.extension in ('broadcast', 'presence')
  and (select realtime.topic()) = 'screen:' || (select auth.uid())::text
);
