// Package api holds the client-side interface surface (intra-module
// import target for the embedded-promotion exercise).
package api

// Sender is the embedded interface; Send is promoted onto embedders.
type Sender interface {
	Send(payload string) error
}

// Client embeds Sender; calling Send on a Client must resolve to the
// promoted api::Sender.Send method, not a synthetic Client method.
type Client struct {
	Sender
	Endpoint string
}

// Dial wires a client to an endpoint.
func Dial(endpoint string) Client {
	return Client{Endpoint: endpoint}
}
