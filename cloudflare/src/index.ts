// Registry routes are added in the next migration PR.
export default {
  fetch() {
    return new Response("Not Found", { status: 404 });
  },
};
