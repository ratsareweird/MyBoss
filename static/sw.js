self.addEventListener("push", (event) => {
  const data = event.data ? event.data.json() : { title: "Tasks", body: "Check your list." };
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      tag: "daily-tasks",
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(clients.openWindow("/"));
});