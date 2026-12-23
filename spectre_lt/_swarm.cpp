// Asks the peers for the blocks a reader needs, each from the peer that delivers it first.
//
// libtorrent's own picker cannot do that. It hands a block to the first peer with room, however slow, starts
// every piece at its first block, and keeps a second or more of requests under way per peer, which all come
// before anything asked after a jump. Python can change none of it.
//
// While a torrent has a reading order, this plugin sends the requests itself and libtorrent's picker rests.
// Everything else stays with libtorrent: it accepts a block it did not ask for like any other, writes it,
// hashes the piece, blames the senders of a bad one. Without an order the torrent downloads as usual.
//
// The plugin uses the public hooks of libtorrent 2.0 and five protected members of its peer connections. Where those are
// depends on the version and on how the library was built. So the plugin only runs with the very library it was built
// for and tried with, see build_native.py.
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <deque>
#include <future>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include <link.h>

#include <boost/asio/ip/tcp.hpp>
#include <boost/asio/post.hpp>
#include <boost/asio/steady_timer.hpp>
#include <boost/python.hpp>
#include <libtorrent/aux_/socket_type.hpp>
#include <libtorrent/address.hpp>
#include <libtorrent/bdecode.hpp>
#include <libtorrent/error_code.hpp>
#include <libtorrent/extensions.hpp>
#include <libtorrent/file_storage.hpp>
#include <libtorrent/peer_connection.hpp>
#include <libtorrent/operations.hpp>
#include <libtorrent/peer_connection_handle.hpp>
#include <libtorrent/peer_connection_interface.hpp>
#include <libtorrent/peer_request.hpp>
#include <libtorrent/session.hpp>
#include <libtorrent/torrent_flags.hpp>
#include <libtorrent/torrent_handle.hpp>
#include <libtorrent/torrent_info.hpp>
#include <libtorrent/torrent_peer.hpp>
#include <libtorrent/version.hpp>

#if LIBTORRENT_VERSION_NUM < 20000 || LIBTORRENT_VERSION_NUM >= 20100
#error "The native scheduler is written for libtorrent 2.0."
#endif
#ifndef LIBRARY
#error "Build it with build_native.py, which tells for which library."
#endif

namespace {

namespace lt = libtorrent;
using steady = std::chrono::steady_clock;
using moment = steady::time_point;

double between(moment const a, moment const b) { return std::chrono::duration<double>(b - a).count(); }

constexpr double under_way = 0.25;      // seconds of blocks each peer is asked for while a reader waits,
constexpr double read_ahead = 0.15;     // and when none does: at a jump all of that is still to come
constexpr double aside = 0.05;          // seconds of read-ahead beside what a reader waits for
constexpr double pause = 0.05;          // seconds without any once it has that: it may be about to jump
constexpr double unknown_pace = 0.13;   // seconds per block of a peer that has sent nothing yet, 1 Mbit/s
constexpr double unknown_trip = 0.10;   // and its round trip
constexpr double doubt = 0.3;           // seconds until its first block is late,
constexpr double patience = 0.5;        // and seconds of silence until those of a peer we know are
constexpr int longest_rest = 4;         // a peer that refuses or loses requests rests for a second, then 2, 4 ... 16
constexpr int amends = 64;              // blocks, for one refusal less on its account
constexpr int lessons = 8;              // blocks until a peer is well known
constexpr int growth = 2;               // so many more requests for each block of a new peer
constexpr int most_blocks = 2000;
constexpr auto check_every = std::chrono::milliseconds(50);
constexpr double compare_every = 2;     // seconds, with what libtorrent has of the pieces in the order

// Never instantiated. A derived class may name the protected members of its base.
struct peer_access : lt::peer_connection
{
	static void ask(lt::peer_connection& peer, lt::peer_request const& r) { (peer.*(&peer_access::write_request))(r); }
	static void cancel(lt::peer_connection& peer, lt::peer_request const& r) { (peer.*(&peer_access::write_cancel))(r); }
	static lt::io_context& context(lt::peer_connection& peer) { return (peer.*(&peer_access::get_context))(); }
	// What the upload limit lets it send now.
	static int& quota(lt::peer_connection& peer) { return (peer.*(&peer_access::m_quota))[upload_channel]; }
};

struct range
{
	int piece, first, end;  // blocks
};

// Once the plugin has failed, every torrent goes back to libtorrent's own picker within a moment, for good. The engine
// looks twice a second, and then does without.
struct
{
	std::mutex mutex;
	std::string why;
	std::atomic<bool> yes{false};
} given_up;

void give_up(std::string const& why)
{
	std::lock_guard<std::mutex> lock(given_up.mutex);
	given_up.why = why;
	given_up.yes = !why.empty();
}

struct swarm;

struct member final : lt::peer_plugin
{
	member(std::shared_ptr<swarm> s, lt::peer_connection_handle const& h, lt::peer_connection& p)
		: owner(std::move(s)), handle(h), peer(p), address(p.remote().address()) {}
	~member() override;

	// Connecting takes one round trip. (libtorrent's own peer_info::rtt is the time its requests take.)
	void on_connected() override
	{
		round_trip = between(made, steady::now());
		hurry();
	}
	// A request is a few bytes. By default TCP keeps those back until the peer has confirmed the ones before,
	// which on a busy line takes a tenth of a second.
	void hurry();
	// An upload limit is for what others get from us. It does not hold up the 17 bytes of a request or a cancel, nor
	// what little waits before them. Behind a block for the peer they wait like everything else.
	void ask(lt::peer_request const& r)
	{
		auto const before = asked.size();
		pass();
		asking = true;
		peer_access::ask(peer, r);
		asking = false;
		// Or else the same block would be asked for again, for ever.
		if (asked.size() <= before) throw std::runtime_error("a request did not get out");
	}
	void cancel(lt::peer_request const& r)
	{
		pass();
		peer_access::cancel(peer, r);
	}
	void pass()
	{
		// Places in all that was ever put in line for this peer. What has left the line is what was sent.
		std::int64_t const sent = peer.statistics().total_payload_upload() + peer.statistics().total_protocol_upload();
		std::int64_t const end = sent + peer.send_buffer_size();
		if (end - ours > 1000) block = end;  // More than a few short messages came behind our last one.
		if (block <= sent) peer_access::quota(peer) = std::max(peer_access::quota(peer), int(end - sent) + 17);
		ours = end + 17;
	}
	bool on_extension_handshake(lt::bdecode_node const& h) override
	{
		if (auto const n = h.dict_find_int_value("reqq"); n > 0) accepts = int(std::min<std::int64_t>(n, most_blocks));
		return true;
	}
	bool on_unchoke() override;
	bool on_choke() override;
	void sent_interested() override;
	void on_disconnect(lt::error_code const&) override;
	void sent_request(lt::peer_request const& r) override;
	void sent_cancel(lt::peer_request const& r) override;
	bool on_reject(lt::peer_request const& r) override;
	bool on_piece(lt::peer_request const& r, lt::span<char const>) override;

	struct request
	{
		lt::peer_request what;
		moment when;
		int before;  // blocks that had come from this peer by then
		bool ours;  // or else libtorrent's own
		moment passed{};  // the first time it answered a later request instead
		int failures = 0;  // of the piece since then
	};

	bool known() const { return pace > 0; }

	// It has stopped sending, for longer than it usually does.
	bool stalled(moment const now) const
	{
		return !asked.empty() && between(std::max(last, asked.front().when), now)
			> std::max({0.6, 2 * silence, 4 * per_block()});
	}

	bool usable(moment const now) const
	{ return open && now >= rests_until && !stalled(now) && handle.is_interesting() && !handle.is_disconnecting(); }

	// It has no room, or no wish. Somebody else gets the block, and this one is left alone for a while, or it would be
	// asked for the same block again in the same moment.
	void rest(moment const now)
	{
		if (now < rests_until) return;
		rests_until = now + std::chrono::seconds(1 << std::min(refusals, longest_rest));
		++refusals;
	}

	// Peers answer in order, give or take a few that come from the disk at different times. One that has answered later
	// requests for a while has lost this one, or never meant to answer.
	bool lost(request const& q, moment const now) const
	{ return q.passed != moment{} && between(q.passed, now) > std::max(patience, 4 * per_block()); }
	// The first of those we have cancelled will hardly come any more.
	void overlook()
	{
		overdue.push_back(dropped.front());
		dropped.pop_front();
	}
	// A cancelled block may still come after its piece has failed, but not after it has failed twice. Or else a peer could
	// save them up, and spoil one try after the other.
	void failed(int const piece)
	{
		for (auto* const list : {&asked, &dropped, &overdue})
			for (auto& q : *list) q.failures += static_cast<int>(q.what.piece) == piece;
		for (auto* const list : {&dropped, &overdue})
			list->erase(std::remove_if(list->begin(), list->end(), [](request const& q) { return q.failures > 1; }), list->end());
	}
	double trip() const { return known() ? nearest : unknown_trip; }
	double per_block() const { return known() ? pace : unknown_pace; }

	// So many requests may be under way. Those we have cancelled may still be in its queue.
	int depth(double const seconds = under_way) const
	{
		int const room = accepts - int(dropped.size());
		if (!known()) return std::min(1, room);
		// Two round trips, or a far peer never gets going: TCP sends twice as much after each. And two bursts, when it
		// sends in bursts: an upload limit in libtorrent lets blocks go twice a second. A slow peer is silent between
		// any two blocks, that is no burst.
		double const time = std::max({seconds, 2 * (round_trip > 0 ? round_trip : nearest),
			silence > std::max(0.25, 3 * pace) ? 2 * silence : 0.0});
		int const blocks = std::max(2, int(std::lround(std::min(time / pace, 1e6))));
		// A few blocks in a burst say little about the next hundred. Begin like TCP.
		return std::min({blocks, room, 1 + growth * received});
	}

	// Seconds until one more block would be here.
	double soonest() const { return std::max(trip(), double(asked.size() + dropped.size() + 1) * per_block()); }

	// Seconds until block number i of those under way should be here. Peers pause for a moment all the time, and
	// then send everything at once: a block is not late before its peer has been silent for a while.
	double remaining(std::size_t const i, moment const now) const
	{
		double const quiet = between(std::max(last, asked.front().when), now);
		// What was cancelled before it is mostly on its way and comes first.
		auto const stale = std::count_if(dropped.begin(), dropped.end(), [&](request const& r) { return r.when <= asked[i].when; });
		double const left = std::max(trip() - between(asked[i].when, now), double(stale + long(i) + 1) * per_block() - quiet);
		return left > 0 ? left : quiet > (known() ? patience : doubt) ? quiet : 0;
	}

	void measure(request const& r, moment now);

	std::shared_ptr<swarm> owner;
	lt::peer_connection_handle handle;
	lt::peer_connection& peer;  // owns this plugin
	lt::address const address;  // The handle is dead already when the plugin goes.
	std::deque<request> asked;
	std::deque<request> dropped;  // cancelled, may come all the same
	std::deque<request> overdue;  // cancelled long ago: counts for nothing, but was asked for
	bool open = false;  // unchoked us
	bool asking = false;  // the request that is being sent is ours
	int accepts = 250;  // requests at once, unless it says otherwise
	std::int64_t ours = 0, block = 0;  // where our last message ends in the line, and the last block for the peer
	int received = 0;  // blocks
	moment const made = steady::now();
	double round_trip = 0;  // seconds, 0 when the peer connected to us
	double nearest = 10;  // seconds, the least a block took
	double pace = 0;  // seconds per block, 0 while unknown
	double silence = 0;  // the longest in the last two seconds with blocks under way
	moment silence_at{}, last{}, busy{};  // busy: since when there has always been a request under way
	double spent = 0;  // seconds on the first blocks
	int refusals = 0;  // and lost requests
	moment rests_until{};
	std::deque<moment> recent;  // blocks of the last second, since then
};

struct swarm final : lt::torrent_plugin, std::enable_shared_from_this<swarm>
{
	explicit swarm(lt::torrent_handle h) : handle(std::move(h)) {}

	std::shared_ptr<lt::peer_plugin> new_connection(lt::peer_connection_handle const& h) override
	{
		auto const native = h.native_handle();
		if (!native || h.type() != lt::connection_type::bittorrent) return {};
		auto const m = std::make_shared<member>(shared_from_this(), h, *native);
		members.push_back(m.get());
		native->no_download(leading);
		m->hurry();  // One that connected to us. The others do it once they are connected.
		start_clock();
		return m;
	}

	void on_piece_pass(lt::piece_index_t const piece) override
	{
		if (!order.empty())
		{
			auto& p = pieces[static_cast<int>(piece)];
			p = piece_state{};
			p.done = true;
		}
		spoilt.erase(static_cast<int>(piece));
		// libtorrent gives a peer a point for each good piece it had a part in, up to 8, but keeps them in four bits,
		// which end at 7. The eighth so makes -8 of its best peers, and the next bad piece they have a part in gets
		// them banned. With this plugin most peers have a part in most pieces.
		for (auto* const m : members)
			if (auto* const p = m->peer.peer_info_struct(); p && p->trust_points == -8) p->trust_points = 7;
	}

	// Somebody sent garbage. The piece is fetched again from one peer alone, while everything else goes on. When it is
	// good then, libtorrent compares it with the bad one block by block, and bans who sent the wrong one. When it is
	// bad again, it was that peer, and libtorrent bans it for that.
	void on_piece_failed(lt::piece_index_t const index) override
	{
		if (order.empty()) return;  // All of this is for libtorrent then.
		// Next it takes two points from everybody who had a part in the piece, and bans at -7. With this plugin that is
		// most peers, in every piece a bad one has spoilt. So points alone ban nobody while somebody reads.
		for (auto* const m : members)
			if (auto* const p = m->peer.peer_info_struct(); p && p->trust_points < -4) p->trust_points = -4;
		int const piece = static_cast<int>(index);
		auto const it = pieces.find(piece);
		if (it == pieces.end()) return;  // Nobody wants it any more.
		auto& again = spoilt[piece];
		again.from = nullptr;
		for (auto const& address : it->second.parts) ++again.blame[address];
		for (auto* const m : members) m->failed(piece);
		it->second.failed = true;
		it->second.parts.clear();
		for (auto& b : it->second.blocks) b = slot{};
		withdraw(piece);
	}

	// All requests for this piece, or for all but this peer.
	void withdraw(int const piece, member const* const but = nullptr)
	{
		later([piece, but](swarm& s)
		{
			for (auto* const m : s.members)
			{
				if (m == but) continue;
				std::vector<lt::peer_request> gone;
				for (auto const& q : m->asked)
					if (static_cast<int>(q.what.piece) == piece) gone.push_back(q.what);
				for (auto const& r : gone) s.cancel(*m, r);
			}
		});
	}

	// May this peer be asked for blocks of this piece? One that was spoilt is for a single peer, for as long as that one
	// goes on: for the fastest, but each failure it had a part in and each time it gave up counts like being four times
	// slower. So a fast peer that spoils one block of each attempt and leaves the rest to others soon loses the piece to
	// an honest one, and an honest one that is very slow does not get it for having had no part in anything.
	bool may(member const& m, int const piece, moment const now)
	{
		if (!m.handle.has_piece(lt::piece_index_t(piece))) return false;
		auto const it = spoilt.find(piece);
		if (it == spoilt.end()) return true;
		if (pieces[piece].failed) return false;
		auto& again = it->second;
		if (!again.from || !again.from->usable(now))
		{
			auto const* const before = again.from;
			if (before) ++again.blame[before->address];
			again.from = nullptr;
			double least = 0;
			for (auto* const other : members)
			{
				if (!other->usable(now) || !other->handle.has_piece(lt::piece_index_t(piece))) continue;
				int const blame = std::min(20, again.blame[other->address]);
				double const cost = std::ldexp(other->per_block(), 2 * blame);
				if (again.from && cost >= least) continue;
				again.from = other;
				least = cost;
			}
			if (before) withdraw(piece, again.from);
		}
		return again.from == &m;
	}

	// While there is an order, libtorrent asks these peers for nothing by itself. When it cannot write, it asks nobody
	// for anything until it is told to try again, and so does this plugin.
	void lead()
	{
		bool const reads = !order.empty();
		bool const now = reads && !(handle.flags() & lt::torrent_flags::upload_mode);
		if (now == leading) return;
		leading = now;
		for (auto* const m : members)
		{
			m->peer.no_download(now);
			m->hurry();
			if (now) continue;
			// libtorrent knows nothing of our requests, and would ask others for the same blocks.
			std::vector<lt::peer_request> gone;
			for (auto const& q : m->asked)
				if (q.ours) gone.push_back(q.what);
			for (auto const& r : gone) cancel(*m, r);
			m->dropped.clear();
			m->overdue.clear();
			// What it was blamed for came of mixing peers. From here on libtorrent does not.
			if (auto* const p = m->peer.peer_info_struct(); p && p->trust_points < 0) p->trust_points = 0;
		}
		if (!reads) hand_back();
	}

	// Nothing stays behind, neither here nor in libtorrent.
	void hand_back()
	{
		pieces.clear();
		spoilt.clear();
		missing = 0;
		// libtorrent asks a peer for more when a block of its own comes in, or when the peer has something new. Those with
		// nothing under way would wait for that forever. A change of what is wanted makes it look at each of them again: of a
		// piece that is here already, or else of one that is not wanted, it changes nothing in the end.
		auto const wanted = handle.get_piece_priorities();
		std::size_t best = 0;
		for (std::size_t p = 0; p < wanted.size(); ++p)
		{
			if (wanted[p] == lt::dont_download) best = p;
			if (!handle.have_piece(lt::piece_index_t(int(p)))) continue;
			best = p;
			break;
		}
		if (wanted.empty()) return;
		lt::piece_index_t const index(static_cast<int>(best));
		handle.piece_priority(index, wanted[best] == lt::dont_download ? lt::default_priority : lt::dont_download);
		handle.piece_priority(index, wanted[best]);
	}

	// Not from within a call of libtorrent, and never with an exception: that would end the process.
	template <typename Action> void later(Action action)
	{
		if (!members.empty()) boost::asio::post(peer_access::context(members.front()->peer),
			[self = shared_from_this(), action] { self->guarded(action); });
	}
	template <typename Action> void guarded(Action action)
	{
		try { action(*this); }
		catch (std::exception const& e)
		{
			if (handle.is_valid()) give_up(std::string("in libtorrent's thread: ") + e.what());  // Or else it was removed.
			order.clear();
			try { lead(); }
			catch (std::exception const&) {}
		}
	}

	struct slot
	{
		bool here = false;
		std::vector<member*> from;  // who was asked for it, longest ago first
		double due = 0;  // seconds until it should be here, for a moment
	};
	struct piece_state
	{
		bool done = false;
		bool failed = false;  // its hash was wrong, and libtorrent has not cleared it yet
		std::vector<slot> blocks;
		std::set<lt::address> parts;  // who sent some of it
	};
	struct retry
	{
		member* from = nullptr;  // the one peer it is fetched from
		std::map<lt::address, int> blame;  // so many failed attempts with a part of theirs, or given up by them
	};

	void take_order(std::vector<range> wanted, int first);
	void compare(bool all);
	void start_clock();
	void check();
	lt::peer_request request_for(int piece, int block) const;
	slot* find(lt::peer_request const& r);
	bool in_order(lt::peer_request const& r) const;
	void forget(member& m, lt::peer_request const& r);
	void cancel(member& m, lt::peer_request const& r);
	void release(member& m);
	void arrived(member& m, lt::peer_request const& r);
	bool give(member& m, moment now);
	void share_out();

	lt::torrent_handle handle;
	std::vector<member*> members;
	std::map<int, piece_state> pieces;
	std::vector<range> order;
	int urgent = 0;  // so many ranges of the order are waited for
	int missing = 0;  // so many of their blocks, at the last look
	moment satisfied{};  // when it became none
	bool leading = false;
	std::shared_ptr<lt::torrent_info const> info;
	int block_size = 0x4000;
	std::map<int, retry> spoilt;  // pieces with a wrong hash
	std::unique_ptr<boost::asio::steady_timer> timer;
	bool ticking = false;
	moment compared{};
	long compared_so_often = 0;
};

// ---- A peer

member::~member()
{
	owner->release(*this);
	auto& all = owner->members;
	all.erase(std::remove(all.begin(), all.end(), this), all.end());
	for (auto& [piece, again] : owner->spoilt)
		if (again.from == this)
		{
			++again.blame[address];
			again.from = nullptr;
		}
}

void member::hurry()
{
	lt::error_code ignored;
	peer.get_socket().set_option(boost::asio::ip::tcp::no_delay(owner->leading), ignored);
}

bool member::on_unchoke()
{
	open = true;
	// libtorrent only takes note of the unchoke after this call.
	if (owner->leading) owner->later([](swarm& s) { s.share_out(); });
	return false;
}

void member::sent_interested()
{
	if (owner->leading) owner->later([](swarm& s) { s.share_out(); });
}

bool member::on_choke()
{
	open = false;
	owner->release(*this);
	if (owner->leading) owner->later([](swarm& s) { s.share_out(); });
	return false;
}

void member::on_disconnect(lt::error_code const&)
{
	open = false;
	owner->release(*this);
	if (owner->leading) owner->later([](swarm& s) { s.share_out(); });
}

// Also for a request of libtorrent's own picker.
void member::sent_request(lt::peer_request const& r)
{
	auto const now = steady::now();
	if (asked.empty())
	{
		busy = now;
		recent.clear();
	}
	asked.push_back({r, now, received, asking});
	if (auto* const s = owner->find(r)) s->from.push_back(this);
}

bool take(std::deque<member::request>& list, lt::peer_request const& r, member::request* const found = nullptr)
{
	auto const it = std::find_if(list.begin(), list.end(), [&](member::request const& q) { return q.what == r; });
	if (it == list.end()) return false;
	if (found) *found = *it;
	list.erase(it);
	return true;
}

// When libtorrent cancels one itself, for example with a deadline from before there was an order.
void member::sent_cancel(lt::peer_request const& r)
{
	request found{};
	if (!take(asked, r, &found)) return;
	owner->forget(*this, r);
	if (owner->leading) dropped.push_back(found);  // Nobody counts them otherwise, or ever takes them off the list.
}

// libtorrent also calls it for our own cancel, when the peer lacks the fast extension.
bool member::on_reject(lt::peer_request const& r)
{
	if (take(dropped, r) || !take(asked, r)) return false;
	owner->forget(*this, r);
	rest(steady::now());
	if (owner->leading) owner->later([](swarm& s) { s.share_out(); });
	return false;
}

bool member::on_piece(lt::peer_request const& r, lt::span<char const>)
{
	auto const now = steady::now();
	request found{};
	// Cancelled too late and asked for again: this answers the first of the two. The other one is cancelled below.
	bool const wanted = take(dropped, r, &found) || take(asked, r, &found);
	if (!wanted && !take(overdue, r) && owner->spoilt.count(static_cast<int>(r.piece)))
	{
		// Somebody has spoilt this piece before, and nobody asked this peer for the block. It goes before libtorrent takes it.
		handle.disconnect(lt::errors::invalid_piece, lt::operation_t::bittorrent, lt::peer_connection_interface::failure);
		return false;
	}
	if (wanted)
	{
		measure(found, now);
		// What was cancelled before this one will not come, and not every peer says so.
		while (!dropped.empty() && dropped.front().when < found.when) overlook();
		for (auto& q : asked)
			if (q.when < found.when && q.passed == moment{}) q.passed = now;
		// libtorrent keeps its own account. Nobody else would clear up here while nobody reads.
		while (!owner->leading && !asked.empty() && asked.front().passed != moment{} && lost(asked.front(), now))
			asked.pop_front();
	}
	owner->arrived(*this, r);
	if (owner->leading) owner->guarded([this, now](swarm& s)
	{
		while (int(asked.size()) < depth() && s.give(*this, now)) {}
	});
	return false;
}

void member::measure(request const& r, moment const now)
{
	double const waited = std::max(0.001, between(r.when, now));
	nearest = std::min(nearest, waited);
	// A round trip cannot take longer than a block. The peer was busy with something else while we connected.
	round_trip = std::min(round_trip, nearest);
	double const quiet = between(std::max(last, r.when), now);
	if (quiet >= silence || between(silence_at, now) > 2)
	{
		silence = quiet;
		silence_at = now;
	}
	// So many blocks came since it was asked, itself included. What was cancelled may be among them, or not.
	int const came = std::max(1, ++received - r.before);
	if (refusals > 0 && received % amends == 0) --refusals;
	if (received <= lessons)
	{
		// The first blocks spend most of their time on the way. What counts is how long the peer was busy with
		// each: since the one before, or since the request could have come back.
		spent += std::max(0.0003, std::min(between(last, now), waited - std::min(round_trip, 0.8 * waited)));
		pace = spent / received;
	}
	else pace = (3 * pace + waited / came) / 4;
	last = now;
	recent.push_back(now);
	while (between(recent.front(), now) > 1) recent.pop_front();
	double const worked = std::min(1.0, between(busy, now));
	// All its time went by on the way: the peer waits for us, not we for the peer. It can do more, nobody knows how much.
	if (waited < 1.25 * round_trip) pace = std::min(pace, waited / came / 2);
	// A burst looks fast, block by block. What came in a whole second does not.
	else if (worked >= 0.5) pace = std::max(pace, worked / double(recent.size()));
}

// ---- The blocks

lt::peer_request swarm::request_for(int const piece, int const block) const
{
	int const start = block * block_size;
	return {lt::piece_index_t(piece), start, std::min(block_size, info->piece_size(lt::piece_index_t(piece)) - start)};
}

swarm::slot* swarm::find(lt::peer_request const& r)
{
	auto const it = pieces.find(static_cast<int>(r.piece));
	if (it == pieces.end()) return nullptr;
	auto const block = std::size_t(r.start / block_size);
	return block < it->second.blocks.size() ? &it->second.blocks[block] : nullptr;
}

bool swarm::in_order(lt::peer_request const& r) const
{
	int const piece = static_cast<int>(r.piece), block = r.start / block_size;
	return std::any_of(order.begin(), order.end(), [&](range const& w)
		{ return w.piece == piece && w.first <= block && block < w.end; });
}

void swarm::forget(member& m, lt::peer_request const& r)
{
	auto* const s = find(r);
	if (!s) return;
	s->from.erase(std::remove(s->from.begin(), s->from.end(), &m), s->from.end());
}

// A peer that has sent the block already is not to blame.
void swarm::cancel(member& m, lt::peer_request const& r)
{
	member::request found{};
	if (!take(m.asked, r, &found)) return;
	forget(m, r);
	m.cancel(r);
	m.dropped.push_back(found);
}

void swarm::release(member& m)
{
	for (auto const& q : m.asked) forget(m, q.what);
	for (auto* const list : {&m.dropped, &m.asked})
	{
		if (leading) m.overdue.insert(m.overdue.end(), list->begin(), list->end());
		list->clear();
	}
}

void swarm::arrived(member& m, lt::peer_request const& r)
{
	auto* const s = find(r);
	if (!s) return;
	s->here = true;
	pieces[static_cast<int>(r.piece)].parts.insert(m.address);
	for (auto* const other : std::exchange(s->from, {})) cancel(*other, r);
}

// Takes over what libtorrent has of the pieces in the order: of the new ones, or of all. After the first look
// the hooks tell the rest, except when a write or a hash failed, or when a check of the files found a piece gone.
void swarm::compare(bool const all)
{
	std::vector<int> open;
	for (auto const& w : order)
	{
		auto const it = pieces.find(w.piece);
		if (it == pieces.end() || (it->second.done ? !handle.have_piece(lt::piece_index_t(w.piece)) : all))
			open.push_back(w.piece);
	}
	std::sort(open.begin(), open.end());
	open.erase(std::unique(open.begin(), open.end()), open.end());
	if (open.empty()) return;
	++compared_so_often;
	auto const partial = handle.get_download_queue();
	auto const& files = info->files();
	for (int const piece : open)
	{
		lt::piece_index_t const index(piece);
		piece_state state;
		bool failed = false;
		if (auto const it = pieces.find(piece); it != pieces.end())
		{
			failed = it->second.failed;
			state.parts = std::move(it->second.parts);
		}
		state.done = handle.have_piece(index);
		if (!state.done)
		{
			int const size = info->piece_size(index);
			state.blocks.resize(std::size_t((size + block_size - 1) / block_size));
		}
		for (auto const& p : partial)
			if (p.piece_index == index)
				for (int i = 0; i < std::min(p.blocks_in_piece, int(state.blocks.size())); ++i)
					state.blocks[std::size_t(i)].here = p.blocks[i].state >= lt::block_info::writing;
		// Nobody sends the padding between two files.
		auto const padding = [&](int const start, int const size)
		{
			auto const slices = files.map_block(index, start, size);
			return std::all_of(slices.begin(), slices.end(), [&](auto const& f) { return files.pad_file_at(f.file_index); });
		};
		for (int i = 0; i < int(state.blocks.size()); ++i)
			if (!state.blocks[std::size_t(i)].here && padding(i * block_size, request_for(piece, i).length))
				state.blocks[std::size_t(i)].here = true;
		// Until libtorrent has cleared a failed piece, it has all its blocks and takes none.
		state.failed = failed && !state.done
			&& std::all_of(state.blocks.begin(), state.blocks.end(), [](slot const& b) { return b.here; });
		if (state.failed) for (auto& b : state.blocks) b.here = false;
		pieces[piece] = std::move(state);
	}
	for (auto* const m : members)
		for (auto const& q : m->asked)
			if (std::binary_search(open.begin(), open.end(), static_cast<int>(q.what.piece)))
				if (auto* const s = find(q.what)) s->from.push_back(m);
}

// The first so many ranges are waited for. What lies outside of the torrent is left out.
void swarm::take_order(std::vector<range> const wanted, int const first)
{
	order.clear();
	urgent = 0;
	if (!info) info = handle.torrent_file();
	if (info)
	{
		block_size = std::min(0x4000, info->piece_length());
		for (std::size_t i = 0; i < wanted.size(); ++i)
		{
			range w = wanted[i];
			if (w.piece < 0 || w.piece >= info->num_pieces()) continue;
			w.first = std::max(w.first, 0);
			w.end = std::min(w.end, (info->piece_size(lt::piece_index_t(w.piece)) + block_size - 1) / block_size);
			if (w.first < w.end) order.push_back(w);
			if (int(i) < first) urgent = int(order.size());
		}
	}
	if (given_up.yes) order.clear();
	lead();
	if (order.empty()) return;
	// What is not in the order any more is looked up again when it comes back.
	std::set<int> here;
	for (auto const& w : order) here.insert(w.piece);
	for (auto it = pieces.begin(); it != pieces.end();) it = here.count(it->first) ? std::next(it) : pieces.erase(it);
	for (auto it = spoilt.begin(); it != spoilt.end();) it = here.count(it->first) ? std::next(it) : spoilt.erase(it);
	compare(false);
	if (leading) for (auto* const m : members)
	{
		// What nobody wants any more.
		std::vector<lt::peer_request> gone;
		for (auto const& q : m->asked)
			if (!in_order(q.what)) gone.push_back(q.what);
		for (auto const& r : gone) cancel(*m, r);
	}
	share_out();
	start_clock();
}

void swarm::start_clock()
{
	if (order.empty() || members.empty() || std::exchange(ticking, true)) return;
	if (!timer) timer = std::make_unique<boost::asio::steady_timer>(peer_access::context(members.front()->peer));
	check();
}

// Finds blocks that are late while no other peer has anything to do.
void swarm::check()
{
	timer->expires_after(check_every);
	timer->async_wait([weak = weak_from_this()](boost::system::error_code const& e)
	{
		auto const self = weak.lock();
		if (e || !self) return;
		// Without a peer there is nothing to do. The next one starts it again.
		if (self->order.empty() || self->members.empty())
		{
			self->ticking = false;
			return;
		}
		self->guarded([](swarm& s)
		{
			if (given_up.yes) s.order.clear();
			s.lead();
			if (!s.leading) return;
			auto const now = steady::now();
			for (auto* const m : s.members)
			{
				while (!m->dropped.empty() && between(m->dropped.front().when, now) > 3) m->overlook();
				while (!m->overdue.empty() && between(m->overdue.front().when, now) > 30) m->overdue.pop_front();
				std::vector<lt::peer_request> gone;
				for (auto const& q : m->asked)
					if (m->lost(q, now)) gone.push_back(q.what);
				if (!gone.empty()) m->rest(now);
				// It has said nothing for so long. Later it gets another chance, like a new one.
				if (!m->asked.empty() && between(std::max(m->last, m->asked.front().when), now) > 10)
				{
					for (auto const& q : m->asked) gone.push_back(q.what);
					m->pace = m->spent = 0;
					m->received = 0;
				}
				for (auto const& r : gone) s.cancel(*m, r);
			}
			if (between(s.compared, now) > compare_every
				|| std::any_of(s.pieces.begin(), s.pieces.end(), [](auto const& p) { return p.second.failed; }))
			{
				s.compared = now;
				s.compare(true);
			}
			s.share_out();
		});
		self->check();
	});
}

// Asks this peer for one more block: the first in the order that a reader waits for and nobody was asked for. When there
// is none that it has, the first one it can deliver clearly sooner than the peer that was asked. False when there is
// nothing for it. Counts what is still missing on the way.
bool swarm::give(member& m, moment const now)
{
	if (!m.usable(now)) return false;
	double const mine = m.soonest();
	auto const has = [&](member const& who, int const piece) { return may(who, piece, now); };
	auto const ask = [&](int const piece, int const block)
	{
		m.ask(request_for(piece, block));
		return true;
	};

	int piece = -1, block = -1, last_piece = -1, last_block = -1;
	int const missed = std::exchange(missing, 0);
	for (int i = 0; i < urgent; ++i)
	{
		auto const& w = order[std::size_t(i)];
		auto& blocks = pieces[w.piece].blocks;
		bool const can = has(m, w.piece);
		for (int b = w.first; b < std::min(w.end, int(blocks.size())); ++b)
		{
			auto& s = blocks[std::size_t(b)];
			missing += !s.here;
			s.due = 1e9;
			if (s.here || !s.from.empty() || !can) continue;
			if (piece < 0) piece = w.piece, block = b;
			last_piece = w.piece, last_block = b;
		}
	}
	if (missed && !missing) satisfied = now;
	if (piece >= 0)
	{
		double rate = 0, sooner = 1e9;  // of the others
		for (auto const* const other : members)
			if (other != &m && other->known() && other->usable(now) && has(*other, piece))
			{
				rate += 1 / other->pace;
				sooner = std::min(sooner, other->soonest());
			}
		if (rate == 0 || (m.known() && mine <= std::max(0.1, sooner))) return ask(piece, block);
		// A block is not for a peer that the others would beat to it, with all that comes before. A slow or a far one
		// gets the first that it delivers in time, if there is any. And none is for a peer that has yet to show what
		// it can do, when others have it and there is anything else to try it on.
		int before = 0;
		for (int i = 0; i < urgent && m.known(); ++i)
		{
			auto const& w = order[std::size_t(i)];
			auto const& blocks = pieces[w.piece].blocks;
			bool const can = has(m, w.piece);
			for (int b = w.first; b < std::min(w.end, int(blocks.size())); ++b)
			{
				auto const& s = blocks[std::size_t(b)];
				if (s.here) continue;
				++before;
				if (can && s.from.empty() && mine <= before / rate + 0.05) return ask(w.piece, b);
			}
		}
	}
	else if (missing)
	{
		for (auto const* const other : members)
			for (std::size_t k = 0; k < other->asked.size(); ++k)
				if (auto* const s = find(other->asked[k].what)) s->due = std::min(s->due, other->remaining(k, now));
		// Most blocks that seem late hold nobody up: something before them comes later still. Look for the first one
		// that does. It has to be worth it: a cancel seldom reaches the other peer in time, so both copies come, and
		// on a full line that costs the reader what the second one saves.
		double until = 2 * mine + 0.1;
		for (int i = 0; i < urgent && piece < 0; ++i)
		{
			auto const& w = order[std::size_t(i)];
			auto const& blocks = pieces[w.piece].blocks;
			bool const can = has(m, w.piece);
			for (int b = w.first; b < std::min(w.end, int(blocks.size())) && piece < 0; ++b)
			{
				auto const& s = blocks[std::size_t(b)];
				if (!can || s.here || s.from.empty() || s.due <= until) continue;
				if (std::count(s.from.begin(), s.from.end(), &m) == 0) piece = w.piece, block = b;
				until = s.due;
			}
		}
		if (piece >= 0)
		{
			// Two at a time. When both are late, the first one has had its chance.
			auto const& from = pieces[piece].blocks[std::size_t(block)].from;
			if (from.size() > 1) cancel(*from.front(), request_for(piece, block));
			return ask(piece, block);
		}
	}
	// A reader that goes on has moved the order within milliseconds. Many jump as soon as they have what they wanted.
	if (!missing && between(satisfied, now) < pause) return false;
	// Whoever has a long queue cannot take over a late block, and has much to finish at the next jump.
	if (missing ? double(m.asked.size() + m.dropped.size()) * m.per_block() > aside
		: int(m.asked.size()) >= m.depth(read_ahead)) return false;
	// A slow peer reads ahead where it is still in time when the reader gets there at full speed, or as far as it goes.
	double rate = 0;
	for (auto const* const other : members)
		if (other != &m && other->known() && other->usable(now)) rate += 1 / other->pace;
	int before = missing, far_piece = -1, far_block = -1;
	for (std::size_t i = std::size_t(urgent); i < order.size(); ++i)
	{
		auto const& w = order[i];
		auto const& blocks = pieces[w.piece].blocks;
		bool const can = has(m, w.piece);
		for (int b = w.first; b < std::min(w.end, int(blocks.size())); ++b)
		{
			auto const& s = blocks[std::size_t(b)];
			if (s.here) continue;
			++before;
			if (!can || !s.from.empty()) continue;
			if (!m.known() || mine * rate <= before) return ask(w.piece, b);
			far_piece = w.piece, far_block = b;
		}
	}
	if (far_piece >= 0) return ask(far_piece, far_block);
	return !m.known() && last_piece >= 0 && ask(last_piece, last_block);
}

// One block at a time, always to the peer that would deliver it first.
void swarm::share_out()
{
	if (!leading) return;
	auto const now = steady::now();
	std::vector<member*> able;
	for (auto* const m : members)
		if (m->usable(now) && int(m->asked.size()) < m->depth()) able.push_back(m);
	while (!able.empty())
	{
		auto const best = std::min_element(able.begin(), able.end(), [](member const* a, member const* b)
			{ return a->soonest() < b->soonest(); });
		member& m = **best;
		if (!give(m, now) || int(m.asked.size()) >= m.depth()) able.erase(best);
	}
}

// ---- Python

struct registry
{
	std::mutex mutex;
	std::map<lt::torrent_handle, std::weak_ptr<swarm>> swarms;
} known;

std::shared_ptr<swarm> find_swarm(lt::torrent_handle const& handle)
{
	std::lock_guard<std::mutex> lock(known.mutex);
	auto const it = known.swarms.find(handle);
	return it != known.swarms.end() ? it->second.lock() : nullptr;
}

// Why it has given up. Empty while all is well.
std::string failure()
{
	std::lock_guard<std::mutex> lock(given_up.mutex);
	return given_up.why;
}

void check_that_it_works() { if (given_up.yes) throw std::runtime_error(failure()); }

// The build id of the libtorrent in this process. The linker computes it from all that it puts into a library.
std::string library()
{
	std::string id;
	dl_iterate_phdr([](dl_phdr_info* const info, std::size_t, void* const result)
	{
		auto const at = [&](ElfW(Phdr) const& part) { return reinterpret_cast<char const*>(info->dlpi_addr + part.p_vaddr); };
		auto const parts = info->dlpi_phdr, end = parts + info->dlpi_phnum;
		auto const* const something = reinterpret_cast<char const*>(&lt::version);
		if (std::none_of(parts, end, [&](ElfW(Phdr) const& part)
			{ return part.p_type == PT_LOAD && something >= at(part) && something < at(part) + part.p_memsz; })) return 0;
		for (auto const* part = parts; part != end; ++part)
		{
			if (part->p_type != PT_NOTE) continue;
			std::size_t const unit = part->p_align > 4 ? 8 : 4;
			auto const padded = [&](std::size_t const size) { return (size + unit - 1) / unit * unit; };
			ElfW(Nhdr) note;
			for (std::size_t i = 0; i + sizeof(note) <= part->p_memsz; )
			{
				std::memcpy(&note, at(*part) + i, sizeof(note));
				std::size_t const name = i + sizeof(note), text = name + padded(note.n_namesz);
				i = text + padded(note.n_descsz);
				if (i > part->p_memsz || note.n_type != NT_GNU_BUILD_ID || note.n_namesz != 4
					|| std::memcmp(at(*part) + name, "GNU", 4) != 0) continue;
				for (std::size_t b = text; b < text + note.n_descsz; ++b)
					for (int const half : {at(*part)[b] >> 4 & 15, at(*part)[b] & 15})
						*static_cast<std::string*>(result) += "0123456789abcdef"[half];
				return 1;
			}
		}
		return 1;
	}, &id);
	return id;
}

// The only door into libtorrent: without it, nothing else here has a torrent to work on. (An exception while the module is loaded
// would not do. Versions of Boost before 1.75 lose what it says and what it is.)
void attach(lt::session& session)
{
	if (library() != LIBRARY) throw std::runtime_error("built for another libtorrent, run build_native again");
	check_that_it_works();
	session.add_extension([](lt::torrent_handle const& h, lt::client_data_t) -> std::shared_ptr<lt::torrent_plugin>
	{
		auto s = std::make_shared<swarm>(h);
		std::lock_guard<std::mutex> lock(known.mutex);
		for (auto it = known.swarms.begin(); it != known.swarms.end();)
			it = it->second.expired() ? known.swarms.erase(it) : std::next(it);
		known.swarms[h] = s;
		return s;
	});
}

// ranges: (piece, first block, end), in reading order. The first `urgent` of them are waited for.
void read_order(lt::torrent_handle handle, boost::python::list const& ranges, int const urgent)
{
	check_that_it_works();
	std::vector<range> order;
	for (int i = 0; i < boost::python::len(ranges); ++i)
	{
		boost::python::object const r = ranges[i];
		order.push_back({boost::python::extract<int>(r[0]), boost::python::extract<int>(r[1]), boost::python::extract<int>(r[2])});
	}
	// All of a plugin belongs to libtorrent's network thread. This is the public way to run something there, and at the
	// end of a session it is as safe as any other call of a handle. No extension is added: the function returns none.
	try
	{
		handle.add_extension([order, urgent](lt::torrent_handle const& h, lt::client_data_t) -> std::shared_ptr<lt::torrent_plugin>
		{
			if (auto const s = find_swarm(h)) s->guarded([&](swarm& it) { it.take_order(order, urgent); });
			return {};
		});
	}
	catch (lt::system_error const&) {}  // The torrent is gone.
}

// What the plugin holds of a torrent, for tests and for whoever looks for a leak. Waits for the network thread.
boost::python::dict look(lt::torrent_handle handle)
{
	auto const answer = std::make_shared<std::promise<std::map<std::string, long>>>();
	auto future = answer->get_future();
	handle.add_extension([answer](lt::torrent_handle const& h, lt::client_data_t) -> std::shared_ptr<lt::torrent_plugin>
	{
		std::map<std::string, long> held;
		if (auto const s = find_swarm(h))
		{
			held = {{"order", s->order.size()}, {"pieces", s->pieces.size()}, {"spoilt", s->spoilt.size()},
				{"ticking", s->ticking}, {"compared", s->compared_so_often}};
			for (auto const* const m : s->members)
			{
				held["cancelled"] += long(m->dropped.size() + m->overdue.size());
				held["ours"] += long(std::count_if(m->asked.begin(), m->asked.end(), [](auto const& q) { return q.ours; }));
			}
		}
		answer->set_value(held);
		return {};
	});
	std::map<std::string, long> held;
	Py_BEGIN_ALLOW_THREADS
	if (future.wait_for(std::chrono::seconds(5)) == std::future_status::ready) held = future.get();
	Py_END_ALLOW_THREADS
	boost::python::dict result;
	for (auto const& [name, count] : held) result[name] = count;
	return result;
}

} // namespace

BOOST_PYTHON_MODULE(_swarm)
{
	boost::python::def("attach", attach);
	boost::python::def("read_order", read_order);
	boost::python::def("failure", failure);
	boost::python::def("give_up", give_up);
	boost::python::def("look", look);
	boost::python::def("library", library);
}
