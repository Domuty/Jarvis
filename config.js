// Supabase project "Remote Screen". The publishable key is meant to be public,
// so it is safe in a website; access is protected by your login.
window.RS_CONFIG = {
  supabaseUrl: "https://vjhhifqmypcqctdelvem.supabase.co",
  supabaseKey: "sb_publishable_n2FBtQt2pZqvD3Dz3MOVrA_ZZxXCboO",

  // Helps phone and computer find each other. Add a TURN server here if
  // connecting over some mobile networks fails (see README).
  iceServers: [
    { urls: "stun:stun.l.google.com:19302" },
    { urls: "stun:stun.cloudflare.com:3478" },
  ],
};
