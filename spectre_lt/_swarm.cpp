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
// The plugin uses the public hooks of libtorrent and five protected members of its peer connections. Where those are
// depends on the version and on how the library was built. So the plugin only runs with the very library it was built
// for and tried with, see build_native.py.
//
// libtorrent 2.1 has the same hooks and members, with the same meaning. Only the names of its inner classes moved.
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <future>
#include <list>
#include <map>
#include <memory>
#include <mutex>
#include <new>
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
#include <libtorrent/operations.hpp>
#include <libtorrent/peer_connection_handle.hpp>
#include <libtorrent/peer_connection_interface.hpp>
#include <libtorrent/peer_request.hpp>
#include <libtorrent/session.hpp>
#include <libtorrent/torrent_flags.hpp>
#include <libtorrent/torrent_handle.hpp>
#include <libtorrent/torrent_info.hpp>
#include <libtorrent/version.hpp>

#if LIBTORRENT_VERSION_NUM < 20000 || LIBTORRENT_VERSION_NUM >= 20200
#error "The native scheduler is written for libtorrent 2.0 and 2.1."
#elif LIBTORRENT_VERSION_NUM < 20100
#include <libtorrent/peer_connection.hpp>
#include <libtorrent/torrent.hpp>
#include <libtorrent/torrent_peer.hpp>
#else  // They are the same there, in another place.
#include <libtorrent/aux_/peer_connection.hpp>
#include <libtorrent/aux_/torrent.hpp>
#include <libtorrent/aux_/torrent_peer.hpp>
#endif
#ifndef LIBRARY
#error "Build it with build_native.py, which tells for which library."
#endif

#ifdef MEMORY_RUNS_OUT  // A build for the tests: the allocation with this number fails, and so many after it.
std::atomic<long> allocations_left{-1}, more_that_fail{0};
std::atomic<int> request_fails{-1}, cancel_fails{-1};  // the next one, and so many allocations after it
void* operator new(std::size_t const size)
{
	if (allocations_left >= 0 && allocations_left-- == 0)
	{
		if (more_that_fail > 0 && more_that_fail--) allocations_left = 0;
		throw std::bad_alloc();
	}
	if (auto* const p = std::malloc(size ? size : 1)) return p;
	throw std::bad_alloc();
}
void perhaps_fail(std::atomic<int>& what)
{
	int const more = what.exchange(-1);
	if (more < 0) return;
	more_that_fail = more - 1;
	allocations_left = more ? 0 : -1;
	throw std::bad_alloc();
}
void operator delete(void* const p) noexcept { std::free(p); }
void operator delete(void* const p, std::size_t) noexcept { std::free(p); }
#endif

namespace {

namespace lt = libtorrent;
#if LIBTORRENT_VERSION_NUM < 20100
namespace inner = lt;
lt::file_storage const& files_of(lt::torrent_info const& info) { return info.files(); }
#else
namespace inner = lt::aux;
lt::file_storage const& files_of(lt::torrent_info const& info) { return info.layout(); }
#endif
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
constexpr double settling = 3;          // seconds until nobody expects an answer to a cancelled request any more
constexpr int longest_rest = 4;         // a peer whose requests come to nothing rests for a second, then 2, 4 ... 16,
constexpr int amends = 64;              // and one step less for so many blocks
constexpr double forgetting = 30;       // or seconds
constexpr int lessons = 8;              // blocks until a peer is well known
constexpr int growth = 2;               // so many more requests for each block of a new peer
constexpr int most_blocks = 2000;
constexpr double opinion = 0.15;        // seconds until one more peer is asked whether a block of zeros is right,
constexpr double enough = 1.5;          // and until a reader who is stopped there waits for the hash of the piece instead
constexpr int most_zeros = 4;           // such blocks in a piece. With more of them the hash is sooner
constexpr int greeting = 700;           // bytes, what a new peer is told before the first request, and that one
constexpr auto check_every = std::chrono::milliseconds(50);
constexpr auto check_disk_every = std::chrono::seconds(1);  // while it is full
constexpr double compare_every = 2;     // seconds, with what libtorrent has of the pieces in the order
constexpr int most_uncalled = 2;        // failed tries of a piece a peer may have had a part in without having been asked
constexpr std::size_t most_records = 1000;  // of peers that had a part in the tries of a piece

// Never instantiated. A derived class may name the protected members of its base.
struct peer_access : inner::peer_connection
{
	static void ask(inner::peer_connection& peer, lt::peer_request const& r)
	{
#ifdef MEMORY_RUNS_OUT
		perhaps_fail(request_fails);
#endif
		(peer.*(&peer_access::write_request))(r);
	}
	static void cancel(inner::peer_connection& peer, lt::peer_request const& r) { (peer.*(&peer_access::write_cancel))(r); }
	static lt::io_context& context(inner::peer_connection& peer) { return (peer.*(&peer_access::get_context))(); }
	// What the upload limit lets it send now.
	static int& quota(inner::peer_connection& peer) { return (peer.*(&peer_access::m_quota))[upload_channel]; }
	// How many requests libtorrent's own picker wants to have under way at it.
	static std::uint16_t& queue(inner::peer_connection& peer) { return peer.*(&peer_access::m_desired_queue_size); }
};

// So many addresses libtorrent may still dial at once, instead of on the next of its seconds. The member is private, but an
// explicit instantiation may name it all the same.
std::uint8_t& allowance(inner::torrent&);
template <std::uint8_t inner::torrent::*member> struct allowance_of
{
	friend std::uint8_t& allowance(inner::torrent& t) { return t.*member; }
};
template struct allowance_of<&inner::torrent::m_connect_boost_counter>;

// Whether these are surely two peers. One may be here twice: by IPv4 and by IPv6, or from two addresses of its own network.
bool surely_two(lt::address const& a, lt::address const& b)
{
	if (a.is_v4() != b.is_v4()) return false;
	if (a.is_v4()) return a != b;
	auto const x = a.to_v6().to_bytes(), y = b.to_v6().to_bytes();
	return !std::equal(x.begin(), x.begin() + 8, y.begin());
}

struct range
{
	int piece, first, end;  // blocks
};

// Once the plugin has failed, every torrent goes back to libtorrent's own picker, for good. The engine looks twice a
// second, and then does without.
struct
{
	std::mutex mutex;
	std::string why;
	std::atomic<bool> yes{false};
} given_up;

// Also without a reason. Python's MemoryError has none.
void give_up(std::string const& why)
{
	std::lock_guard<std::mutex> lock(given_up.mutex);
	given_up.yes = true;
	given_up.why = why;
}

// For the tests.
void start_over()
{
	std::lock_guard<std::mutex> lock(given_up.mutex);
	given_up.why.clear();
	given_up.yes = false;
}

// The same in libtorrent's thread, also when there is no memory left to say why. The first reason counts.
void failed(char const* const why) noexcept
{
	try
	{
		std::lock_guard<std::mutex> lock(given_up.mutex);
		if (!given_up.yes) given_up.why = std::string("in libtorrent's thread: ") + why;
	}
	catch (...) {}
	given_up.yes = true;
}

// What is known about blocks of nothing but zeros. The one part of a plugin that other threads look at.
struct opinions
{
	using place = std::pair<int, int>;  // piece, block
	std::mutex mutex;
	std::condition_variable news;
	std::map<place, moment> stops;  // where a reader is stopped, and since when
	std::map<place, bool> said;  // whether another peer says the same. Also false when nobody can be asked
	std::set<int> passed;  // pieces whose hash was right

	template <typename Change> void note(Change const& change)
	{
		{
			std::lock_guard<std::mutex> lock(mutex);
			change();
		}
		news.notify_all();
	}
	bool anybody()
	{
		std::lock_guard<std::mutex> lock(mutex);
		return !stops.empty();
	}
	void say(place const& where, bool const same)
	{
		note([&]
		{
			stops.erase(where);
			said[where] = same;
		});
	}
	// Forgets the pieces for which this holds.
	template <typename Which> void forget(Which const& which)
	{
		auto const clear = [&](auto& known)
		{
			for (auto it = known.begin(); it != known.end();) it = which(it->first.first) ? known.erase(it) : std::next(it);
		};
		note([&]
		{
			clear(stops);
			clear(said);
			for (auto it = passed.begin(); it != passed.end();) it = which(*it) ? passed.erase(it) : std::next(it);
		});
	}
};

struct swarm;

// A peer, and what becomes of the requests it gets: ours, and those of libtorrent's own picker.
struct member final : lt::peer_plugin
{
	member(std::shared_ptr<swarm> s, lt::peer_connection_handle const& h, inner::peer_connection& p)
		: owner(std::move(s)), handle(h), peer(p), address(p.remote().address()) {}
	~member() override;

	// Connecting takes one round trip. (libtorrent's own peer_info::rtt is the time its requests take.)
	void on_connected() override
	{
		round_trip = between(made, steady::now());
		hurry();
		greet();
	}
	bool on_handshake(lt::span<char const> const features) override
	{
		fast = features[7] & 4;
		// Until a BitComet has said how many requests it takes, libtorrent gives it no more than these either.
		auto const id = handle.pid();
		if (id[0] == '-' && id[1] == 'B' && id[2] == 'C' && id[7] == '-') accepts = 50;
		return true;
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
	bool on_piece(lt::peer_request const& r, lt::span<char const> data) override;

	struct request
	{
		lt::peer_request what;
		moment when;
		std::int64_t before;  // blocks that had come from this peer by then
		bool ours;  // or else libtorrent's own
		moment passed{};  // the first time it answered a later request instead
		moment cancelled{};
	};

	enum class fate { came, refused, choked, cancelled, gone };

	// A request is a few bytes. By default TCP keeps those back until the peer has confirmed the ones before,
	// which on a busy line takes a tenth of a second.
	void hurry();
	void greet();
	void ask(lt::peer_request const& r);
	void cancel(lt::peer_request const& r);
	void pass();
	bool over(lt::peer_request r, fate how, request* found = nullptr);
	void leave();
	void give_back();
	void rest(moment now);
	void measure(request const& r, moment now);

	bool known() const { return pace > 0; }

	// It has stopped sending, for longer than it usually does.
	bool stalled(moment const now) const
	{
		return !asked.empty() && between(std::max(last, asked.front().when), now)
			> std::max({0.6, 2 * silence, 4 * per_block()});
	}

	bool usable(moment const now) const
	{ return open && now >= rests_until && !stalled(now) && handle.is_interesting() && !handle.is_disconnecting(); }

	// Peers answer in order, give or take a few that come from the disk at different times. One that has answered later
	// requests for a while has lost this one, or never meant to answer.
	bool lost(request const& q, moment const now) const
	{ return q.passed != moment{} && between(q.passed, now) > std::max(patience, 4 * per_block()); }
	double trip() const { return known() ? nearest : unknown_trip; }
	double per_block() const { return known() ? pace : unknown_pace; }

	// So many requests may be under way. Those that were cancelled may still be in its queue.
	int depth(double const seconds = under_way) const
	{
		int const room = accepts - int(cancelled.size());
		if (!known()) return std::min(1, room);
		// Two round trips, or a far peer never gets going: TCP sends twice as much after each. And two bursts, when it
		// sends in bursts: an upload limit in libtorrent lets blocks go twice a second. A slow peer is silent between
		// any two blocks, that is no burst.
		double const time = std::max({seconds, 2 * (round_trip > 0 ? round_trip : nearest),
			silence > std::max(0.25, 3 * pace) ? 2 * silence : 0.0});
		int const blocks = std::max(2, int(std::lround(std::min(time / pace, 1e6))));
		// A few blocks in a burst say little about the next hundred. Begin like TCP.
		return std::min({blocks, room, 1 + growth * int(std::min<std::int64_t>(received, most_blocks))});
	}

	// Seconds until one more block would be here.
	double soonest() const { return std::max(trip(), double(asked.size() + cancelled.size() + 1) * per_block()); }

	// Seconds until block number i of those under way should be here. Peers pause for a moment all the time, and
	// then send everything at once: a block is not late before its peer has been silent for a while.
	double remaining(std::size_t const i, moment const now) const
	{
		double const quiet = between(std::max(last, asked.front().when), now);
		// What was cancelled before it is mostly on its way and comes first.
		auto const stale = std::count_if(cancelled.begin(), cancelled.end(), [&](request const& r) { return r.when <= asked[i].when; });
		double const left = std::max(trip() - between(asked[i].when, now), double(stale + long(i) + 1) * per_block() - quiet);
		return left > 0 ? left : quiet > (known() ? patience : doubt) ? quiet : 0;
	}

	std::shared_ptr<swarm> owner;
	lt::peer_connection_handle handle;
	inner::peer_connection& peer;  // owns this plugin
	lt::address const address;
	// Not deques. GCC 15 and later leave out a write that only matters when the second allocation of a push_back fails, and
	// then a deque points into memory it has given back.
	std::vector<request> asked;  // under way
	std::vector<request> cancelled;  // and not answered yet
	bool open = false;  // unchoked us
	bool fast = false;  // answers every request, with the block or with a refusal
	bool asking = false;  // the request that is being sent is ours
	int accepts = 250;  // requests at once, unless it says otherwise
	std::int64_t ours = 0, block = 0;  // where our last message ends in the line, and the last block for the peer
	std::int64_t received = 0;  // blocks
	moment const made = steady::now();
	double round_trip = 0;  // seconds, 0 when the peer connected to us
	double nearest = 10;  // seconds, the least a block took
	double pace = 0;  // seconds per block, 0 while unknown
	double silence = 0;  // the longest in the last two seconds with blocks under way
	moment silence_at{}, last{}, busy{};  // busy: since when there has always been a request under way
	double spent = 0;  // seconds on the first blocks
	int steps = 0;  // how long it rests the next time
	moment rested{}, rests_until{};  // the last time it was sent to rest
	std::int64_t received_then = 0;
	std::list<moment> recent;  // blocks of the last second, since then
};

struct swarm final : lt::torrent_plugin, std::enable_shared_from_this<swarm>
{
	explicit swarm(lt::torrent_handle h) : handle(std::move(h)) {}

	std::shared_ptr<lt::peer_plugin> new_connection(lt::peer_connection_handle const& h) override
	{
		std::shared_ptr<member> m;
		guarded([&](swarm&)
		{
			auto const native = h.native_handle();
			if (given_up.yes || !native || h.type() != lt::connection_type::bittorrent) return;
			auto const made = std::make_shared<member>(shared_from_this(), h, *native);
			members.push_back(made.get());
			native->no_download(reads);
			made->hurry();  // One that connected to us. The others do it once they are connected.
			made->greet();
			start_clock();
			m = made;
		});
		return m;
	}

	// Whom the DHT or a tracker names, libtorrent dials at once, up to an allowance for each torrent. But as soon as one of
	// them has refused, it wastes all that is left: that peer still counts as one to dial, and may not be dialled again yet.
	// Hundreds of others then wait for the next of its seconds while a film opens. So each address brings its own allowance.
	// How many connections there may be is for the engine to say.
	void on_add_peer(lt::tcp::endpoint const&, lt::peer_source_flags_t, lt::add_peer_flags_t const flags) override
	{
		if (!reads || !(flags & lt::torrent_plugin::first_time)) return;
		if (auto const t = handle.native_handle())
			if (auto& left = allowance(*t); left < 255) ++left;
	}

	void on_piece_pass(lt::piece_index_t const piece) override
	{
		guarded([&](swarm&)
		{
			int const number = static_cast<int>(piece);
			if (auto const it = pieces.find(number); it != pieces.end())
			{
				heard->note([&] { heard->passed.insert(number); });
				auto const& blocks = it->second.blocks;
				if (many_zeros(blocks)) blank.insert(number);
				// Whoever was asked for an opinion on one of them.
				if (std::any_of(blocks.begin(), blocks.end(), [](slot const& b) { return !b.from.empty(); })) withdraw(number);
				it->second = piece_state{};
				it->second.done = true;
			}
			spoilt.erase(number);
			// libtorrent gives a peer a point for each good piece it had a part in, up to 8, but keeps them in four bits,
			// which end at 7. The eighth so makes -8 of its best peers, and the next bad piece they have a part in gets
			// them banned. With this plugin most peers have a part in most pieces.
			for (auto* const m : members)
				if (auto* const p = m->peer.peer_info_struct(); p && p->trust_points == -8) p->trust_points = 7;
		});
	}

	// Somebody sent garbage. The piece is fetched again from one peer alone, while everything else goes on. When it is
	// good then, libtorrent compares it with the bad one block by block, and bans who sent the wrong one. When it is
	// bad again, it was that peer, and libtorrent bans it for that.
	void on_piece_failed(lt::piece_index_t const index) override
	{
		guarded([&](swarm&)
		{
			if (order.empty()) return;  // All of this is for libtorrent then.
			// Next it takes two points from everybody who had a part in the piece, and bans at -7. With this plugin that is
			// most peers, in every piece a bad one has spoilt. So points alone ban nobody while somebody reads.
			for (auto* const m : members)
				if (auto* const p = m->peer.peer_info_struct(); p && p->trust_points < -4) p->trust_points = -4;
			int const piece = static_cast<int>(index);
			auto const it = pieces.find(piece);
			if (it == pieces.end()) return;  // Nobody wants it any more.
			auto& tries = spoilt[piece];
			tries.from = nullptr;
			tries.make_room();
			for (auto const& [address, uncalled] : it->second.parts)
			{
				auto& r = tries.records[address];
				++r.blame;
				r.uncalled += uncalled;
			}
			heard->forget([&](int const p) { return p == piece; });
			it->second.failed = true;
			it->second.parts.clear();
			for (auto& b : it->second.blocks) b = slot{};
			withdraw(piece);
		});
	}

	// All requests for this piece, or for all but this peer.
	void withdraw(int const piece, member const* const but = nullptr)
	{
		later([piece, but](swarm& s)
		{
			for (auto* const m : s.members)
				if (m != but) s.cancel(*m, [&](member::request const& q) { return static_cast<int>(q.what.piece) == piece; });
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
		auto& tries = it->second;
		if (!tries.from || !tries.from->usable(now))
		{
			auto const* const before = std::exchange(tries.from, nullptr);
			tries.make_room();
			if (before) ++tries.records[before->address].blame;
			double least = 0;
			for (auto* const other : members)
			{
				if (!other->usable(now) || !other->handle.has_piece(lt::piece_index_t(piece))) continue;
				double const cost = std::ldexp(other->per_block(), 2 * std::min(20, tries.of(other->address).blame));
				if (tries.from && cost >= least) continue;
				tries.from = other;
				least = cost;
			}
			if (before) withdraw(piece, tries.from);
		}
		return tries.from == &m;
	}

	// libtorrent takes a block from whoever sends it, asked or not. Honest peers do that when a cancel comes too late, bad ones
	// to spoil the next try as well. So a peer is not believed any more once two tries have failed that it had such a part in.
	bool spoils(member const& m, lt::peer_request const& r)
	{
		auto const it = spoilt.find(static_cast<int>(r.piece));
		auto const* const s = find(r);
		return it != spoilt.end() && s && !s->here && it->second.of(m.address).uncalled >= most_uncalled;
	}

	// May we ask for blocks? While there is an order the peers are ours, and libtorrent's own picker rests. A full disk does
	// not change that. But then libtorrent takes no blocks until the engine tells it to try again.
	bool asks() const { return reads && !full && !given_up.yes; }

	void lead()
	{
		bool const now = !order.empty(), before = std::exchange(reads, now);
		full = now && (handle.flags() & lt::torrent_flags::upload_mode);
		if (now && !before) for (auto* const m : members)
		{
			m->peer.no_download(true);
			m->hurry();
		}
		if (!asks()) for (auto* const m : members) cancel(*m, [](member::request const& q) { return q.ours; });
		if (now) return;
		pieces.clear();
		spoilt.clear();
		blank.clear();
		heard->forget([](int) { return true; });
		missing = 0;
		// What a peer was blamed for came of mixing peers. From here on libtorrent does not.
		if (before) for (auto* const m : members)
			if (auto* const p = m->peer.peer_info_struct(); p && p->trust_points < 0) p->trust_points = 0;
		bool some = false;
		for (auto* const m : members) some |= let_go(*m);
		if (some) wake();
	}

	// libtorrent gets a peer back as soon as none of our requests can be in its queue any more. It knows nothing of them, and
	// asks at once for as much as the peer takes.
	bool let_go(member& m)
	{
		if (reads || !m.peer.no_download() || !m.cancelled.empty()) return false;
		m.give_back();
		return true;
	}

	// libtorrent asks a peer for more when a block comes in, or when the peer has something new. Those with nothing under way
	// would wait for that forever. When what is wanted changes, it looks at each of them again. One piece off and on again
	// is such a change. In a single call: after the first of two, a torrent that lacks nothing else would be finished.
	void wake()
	{
		lt::piece_index_t const piece(0);
		auto const before = handle.piece_priority(piece);
		handle.prioritize_pieces(std::vector<std::pair<lt::piece_index_t, lt::download_priority_t>>{
			{piece, before == lt::dont_download ? lt::default_priority : lt::dont_download}, {piece, before}});
	}

	// Everything the plugin does goes through here. libtorrent calls it in the middle of its own work, and an exception there costs
	// a connection, a torrent or the whole session. From our own clock it would end the process. So none gets out: the
	// plugin gives up instead, and libtorrent has its peers back. False is what the hooks tell libtorrent: go on.
	template <typename Action> bool guarded(Action const& action) noexcept
	{
		try { action(*this); }
		catch (std::exception const& e) { fail(e.what()); }
		catch (...) { fail("an unknown error"); }
		return false;
	}
	void fail(char const* const why) noexcept
	{
		if (std::exchange(failing, true)) return;
		if (handle.is_valid()) failed(why);  // Or else it was removed.
		order.clear();
		reads = full = due = false;
		pieces.clear();
		spoilt.clear();
		blank.clear();
		heard->forget([](int) { return true; });
		for (auto* const m : members) m->give_back();
		// Each of these for itself: there may be no memory for one of them, and for the next there is.
		auto const attempt = [](auto const& what)
		{
			try { what(); }
			catch (...) {}
		};
		for (auto* const m : members) attempt([&] { cancel(*m, [](member::request const& q) { return q.ours; }); });
		attempt([&]
		{
			if (!members.empty()) boost::asio::post(peer_access::context(members.front()->peer),
				[self = shared_from_this(), attempt] { attempt([&] { self->wake(); }); });
		});
		failing = false;
	}

	// Not from within a call of libtorrent.
	template <typename Action> void later(Action action)
	{
		if (!members.empty()) boost::asio::post(peer_access::context(members.front()->peer),
			[self = shared_from_this(), action] { self->guarded(action); });
	}
	// Once for all that happens until then.
	void share_out_soon()
	{
		if (!asks() || members.empty() || std::exchange(due, true)) return;
		later([](swarm& s)
		{
			s.due = false;
			s.share_out();
		});
	}

	template <typename Which> void cancel(member& m, Which const& which)
	{
		std::vector<lt::peer_request> gone;
		for (auto const& q : m.asked)
			if (which(q)) gone.push_back(q.what);
		for (auto const& r : gone) m.cancel(r);
	}

	struct slot
	{
		bool here = false;
		bool zeros = false;  // and holds nothing but that,
		bool settled = false;  // which another peer has confirmed or not
		lt::address whose;  // who sent it. Unspecified when nobody was looking
		moment again{};  // the last time that somebody else was asked
		std::vector<member*> from;  // who was asked for it, longest ago first
		double due = 0;  // seconds until it should be here, for a moment
	};
	struct piece_state
	{
		bool done = false;
		bool failed = false;  // its hash was wrong, and libtorrent has not cleared it yet
		std::vector<slot> blocks;
		std::map<lt::address, bool> parts;  // who sent some of it, and whether uncalled for
	};
	struct record
	{
		int blame = 0;  // failed tries it had a part in, and times it gave up
		int uncalled = 0;  // failed tries it had a part in without having been asked
	};
	struct retry
	{
		member* from = nullptr;  // the one peer it is fetched from
		std::map<lt::address, record> records;

		record of(lt::address const& a) const
		{
			auto const it = records.find(a);
			return it != records.end() ? it->second : record{};
		}
		void make_room() { if (records.size() > most_records) records.clear(); }
	};

	static bool many_zeros(std::vector<slot> const& blocks)
	{ return std::count_if(blocks.begin(), blocks.end(), [](slot const& b) { return b.here && b.zeros; }) > most_zeros; }

	void take_order(std::vector<range> wanted, int first);
	void compare(bool all);
	void start_clock();
	void check();
	lt::peer_request request_for(int piece, int block) const;
	slot* find(lt::peer_request const& r);
	bool in_order(lt::peer_request const& r) const;
	void arrived(member& m, lt::peer_request const& r, bool uncalled, bool zeros);
	void consult(moment now);
	void consult(int piece, int block, moment now);
	bool give(member& m, moment now);
	void share_out();

	lt::torrent_handle handle;
	std::vector<member*> members;
	std::map<int, piece_state> pieces;
	std::vector<range> order;
	int urgent = 0;  // so many ranges of the order are waited for
	int missing = 0;  // so many of their blocks, at the last look
	moment satisfied{};  // when it became none
	bool reads = false;  // somebody does
	bool full = false;  // the disk is
	bool due = false;  // share_out() is
	bool failing = false;
	std::shared_ptr<lt::torrent_info const> info;
	int block_size = 0x4000;
	std::map<int, retry> spoilt;  // pieces with a wrong hash
	std::set<int> blank;  // and those with many blocks of zeros
	std::shared_ptr<opinions> const heard = std::make_shared<opinions>();
	std::unique_ptr<boost::asio::steady_timer> timer;
	bool ticking = false;
	moment compared{};
	long checks = 0, comparisons = 0;
};

// ---- A peer

bool take(std::vector<member::request>& list, lt::peer_request const& r, member::request* const found = nullptr)
{
	auto const it = std::find_if(list.begin(), list.end(), [&](member::request const& q) { return q.what == r; });
	if (it == list.end()) return false;
	if (found) *found = *it;
	list.erase(it);
	return true;
}

member::~member()
{
	leave();
	auto& all = owner->members;
	all.erase(std::remove(all.begin(), all.end(), this), all.end());
	for (auto& [piece, tries] : owner->spoilt)
		if (tries.from == this) tries.from = nullptr;
}

void member::hurry()
{
	lt::error_code ignored;
	peer.get_socket().set_option(boost::asio::ip::tcp::no_delay(peer.no_download()), ignored);
}

// libtorrent has it back. In its slow start it wants one more request under way for each block that comes, and ours counted
// too. So a peer could get work for many seconds at once, and the others none. Now each begins with what it sends in one.
void member::give_back()
{
	if (known()) peer_access::queue(peer) = std::uint16_t(std::min(double(accepts), std::max(2.0, 1 / pace)));
	peer.no_download(false);
	hurry();
}

// An upload limit is for what others get from us. It does not hold up the 17 bytes of a request or a cancel, nor what little
// waits before them. Behind a block for the peer they wait like everything else.
void member::pass()
{
	// Places in all that was ever put in line for this peer. What has left the line is what was sent.
	std::int64_t const sent = peer.statistics().total_payload_upload() + peer.statistics().total_protocol_upload();
	std::int64_t const end = sent + peer.send_buffer_size();
	if (end - ours > 1000) block = end;  // More than a few short messages came behind our last one.
	if (block <= sent) peer_access::quota(peer) = std::max(peer_access::quota(peer), int(end - sent) + 17);
	ours = end + 17;
}

// Under an upload limit libtorrent lets a peer send on the next tick of its clock, every 25 ms. The first request comes after
// two such waits, one before our handshake and one before we say that we are interested. What has once begun to wait can not
// be hurried any more: a short message joins the one that waits, and libtorrent does not look whether it might go.
void member::greet()
{
	if (owner->reads) peer_access::quota(peer) = std::max(peer_access::quota(peer), greeting);
}

void member::ask(lt::peer_request const& r)
{
	auto const before = asked.size();
	pass();
	asking = true;
	try { peer_access::ask(peer, r); }
	catch (...)
	{
		asking = false;  // What follows is libtorrent's.
		throw;
	}
	asking = false;
	// Or else the same block would be asked for again, for ever.
	if (asked.size() <= before) throw std::runtime_error("a request did not get out");
}

void member::cancel(lt::peer_request const& r)
{
	// Not the block that is arriving, it is too late for that. libtorrent takes a cancelled one off the list of a peer that
	// cannot refuse. It would throw away what still comes of it, and count it as under way for ever.
	// When it has just come, this is about a second request for it.
	auto const arriving = peer.downloading_piece_progress();
	if (arriving.piece_index == r.piece && arriving.block_index == r.start / owner->block_size
		&& (!fast || arriving.bytes_downloaded < arriving.full_block_bytes))
	{
		over(r, fate::cancelled);
		return;
	}
	pass();
	peer_access::cancel(peer, r);
}

// ---- The life of a request. It begins here, also when it is one of libtorrent's own picker,

void member::sent_request(lt::peer_request const& r)
{
	owner->guarded([&](swarm& s)
	{
		auto const now = steady::now();
		if (asked.empty())
		{
			busy = now;
			recent.clear();
		}
		asked.push_back({r, now, received, asking});
		if (auto* const b = s.find(r)) b->from.push_back(this);
	});
}

// and it ends here, whatever ends it. Its block is free for others then.
bool member::over(lt::peer_request const r, fate const how, request* const found)
{
	request q{};
	if (!take(asked, r, &q)) return false;
	if (auto* const b = owner->find(r)) b->from.erase(std::remove(b->from.begin(), b->from.end(), this), b->from.end());
	if (found) *found = q;
	if (how == fate::refused || how == fate::choked) rest(steady::now());
	// The peer has yet to answer: the block may be on its way, or the request still in its queue. A choke empties that, but
	// with the fast extension it says so for each. While nobody reads, libtorrent keeps account of its own.
	if ((how == fate::cancelled || (how == fate::choked && fast)) && (owner->reads || q.ours))
	{
		q.cancelled = steady::now();
		cancelled.push_back(q);
	}
	return true;
}

// The block has come: for this request, for one that was cancelled too late, or for none that we know of.
bool member::on_piece(lt::peer_request const& r, lt::span<char const> const data)
{
	bool const zeros = !data.empty() && std::all_of(data.begin(), data.end(), [](char const c) { return c == 0; });
	return owner->guarded([&](swarm& s)
	{
		auto const now = steady::now();
		request found{};
		// Cancelled too late and asked for again: this answers the first of the two. The other one is cancelled below.
		bool const late = take(cancelled, r, &found), wanted = !late && over(r, fate::came, &found);
		if (!wanted && !late && s.spoils(*this, r))
		{
			handle.disconnect(lt::errors::invalid_piece, lt::operation_t::bittorrent, lt::peer_connection_interface::failure);
			return;
		}
		if (wanted || late)
		{
			measure(found, now);
			for (auto& q : asked)
				if (q.when < found.when && q.passed == moment{}) q.passed = now;
			// Without a word about it, a peer has thrown away what was cancelled before this one.
			if (!fast) cancelled.erase(std::remove_if(cancelled.begin(), cancelled.end(),
				[&](request const& q) { return q.when < found.when; }), cancelled.end());
		}
		s.arrived(*this, r, !wanted && !late, zeros);
		s.let_go(*this);
		while (int(asked.size()) < depth() && s.give(*this, now)) {}
	});
}

// It was cancelled, by us or by libtorrent.
void member::sent_cancel(lt::peer_request const& r)
{
	owner->guarded([&](swarm&)
	{
		over(r, fate::cancelled);
#ifdef MEMORY_RUNS_OUT
		perhaps_fail(cancel_fails);
#endif
	});
}

// The peer refuses it, or confirms a cancel.
bool member::on_reject(lt::peer_request const& r)
{
	return owner->guarded([&](swarm& s)
	{
		if (!fast) return;  // The peer cannot say that. libtorrent does, with each cancel and after a choke.
		if (!take(cancelled, r)) over(r, fate::refused);
		s.let_go(*this);
		s.share_out_soon();
	});
}

// The peer refuses all of them,
bool member::on_choke()
{
	return owner->guarded([&](swarm& s)
	{
		open = false;
		while (!asked.empty()) over(asked.front().what, fate::choked);
		if (!fast) cancelled.clear();
		s.let_go(*this);
		s.share_out_soon();
	});
}

// or is gone.
void member::on_disconnect(lt::error_code const&)
{
	owner->guarded([&](swarm& s)
	{
		open = false;
		leave();
		s.share_out_soon();
	});
}

void member::leave()
{
	while (!asked.empty()) over(asked.front().what, fate::gone);
	cancelled.clear();
}

// A request came to nothing, and it was the peer's doing: it refused it, choked us, lost it or fell silent. Somebody else gets
// the block, and this one is left alone for a second. Or else it would be asked for the same block again in the same
// moment, as fast as it can refuse. Each time it takes twice as long.
void member::rest(moment const now)
{
	if (!owner->reads || now < rests_until) return;
	auto const better = (received - received_then) / amends + std::int64_t(between(rested, now) / forgetting);
	steps = int(std::max<std::int64_t>(0, steps - better));
	rests_until = now + std::chrono::seconds(1 << steps);
	steps = std::min(steps + 1, longest_rest);
	rested = now;
	received_then = received;
}

bool member::on_unchoke()
{
	return owner->guarded([&](swarm& s)
	{
		open = true;
		s.share_out_soon();  // libtorrent only takes note of the unchoke after this call.
	});
}

void member::sent_interested()
{
	owner->guarded([](swarm& s) { s.share_out_soon(); });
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
	auto const came = double(std::max<std::int64_t>(1, ++received - r.before));
	if (received <= lessons)
	{
		// The first blocks spend most of their time on the way. What counts is how long the peer was busy with
		// each: since the one before, or since the request could have come back.
		spent += std::max(0.0003, std::min(between(last, now), waited - std::min(round_trip, 0.8 * waited)));
		pace = spent / double(received);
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

void swarm::arrived(member& m, lt::peer_request const& r, bool const uncalled, bool const zeros)
{
	int const piece = static_cast<int>(r.piece);
	auto const it = pieces.find(piece);
	auto* const b = find(r);
	if (!b) return;
	if (b->here)  // libtorrent has it already.
	{
		// Unless it was asked for, that is nobody's opinion.
		if (uncalled || !b->zeros || b->settled) return;
		if (b->whose.is_unspecified() && zeros)  // The first one may be who had sent it.
		{
			b->whose = m.address;
			return share_out_soon();
		}
		if (!b->whose.is_unspecified() && !surely_two(b->whose, m.address)) return;  // Nobody has two.
		b->settled = true;
		heard->say({piece, r.start / block_size}, zeros);
	}
	else
	{
		it->second.parts[m.address] |= uncalled;
		if (it->second.failed) return;  // It may have cleared the piece since, or not. The next look tells.
		b->here = true;
		b->zeros = zeros;
		b->whose = m.address;
		if (zeros && heard->anybody()) share_out_soon();  // It may be the next one for a reader who is stopped.
	}
	for (auto* const other : std::exchange(b->from, {})) other->cancel(r);
}

// Films have practically no block of nothing but zeros. But a peer whose own file lacks one sends it like that. So a reader
// who does not wait for the hash gets such a block only when another peer says the same. This is about those that somebody is
// stopped at.
void swarm::consult(moment const now)
{
	std::vector<opinions::place> stops;
	{
		std::lock_guard<std::mutex> lock(heard->mutex);
		for (auto const& [where, since] : heard->stops)
			if (between(since, now) < enough) stops.push_back(where);
	}
	for (auto const& [piece, block] : stops) consult(piece, block, now);
}

// Two peers are asked at once, and then one more at a time, or a slow one could hold it up. The same goes for the few blocks of
// zeros behind it in the same piece. They may go beyond depth(), they are the next that the reader needs. libtorrent treats the
// answers like any block that comes twice. Where there are many such blocks, as in the image of an empty disk, asking for each
// would take longer than the hash. The same when nobody can be asked.
void swarm::consult(int const piece, int const block, moment const now)
{
	auto const it = asks() && !spoilt.count(piece) ? pieces.find(piece) : pieces.end();
	if (it == pieces.end() || it->second.failed || block >= int(it->second.blocks.size()) || !it->second.blocks[std::size_t(block)].here)
		return heard->say({piece, block}, false);
	auto& blocks = it->second.blocks;
	blocks[std::size_t(block)].zeros = true;  // Or it came when nobody was looking.
	if (many_zeros(blocks) || blank.count(piece) || (block == 0 && blank.count(piece - 1)))
	{
		blank.insert(piece);
		return heard->say({piece, block}, false);
	}
	bool hope = false;
	for (int b = block; b < int(blocks.size()); ++b)
	{
		auto& s = blocks[std::size_t(b)];
		while (s.here && s.zeros && !s.settled
			&& (s.from.size() < 2 || (s.from.size() < 4 && between(s.again, now) > opinion)))
		{
			member* best = nullptr;
			for (auto* const m : members)
			{
				if ((!s.whose.is_unspecified() && !surely_two(m->address, s.whose)) || std::any_of(s.from.begin(), s.from.end(),
					[&](member const* const o) { return !surely_two(o->address, m->address); })) continue;
				// Somebody who was dialled a moment ago may have something to say in the next.
				if (!m->open) hope |= between(m->made, now) < 1;
				if (!m->usable(now) || !m->handle.has_piece(lt::piece_index_t(piece))) continue;
				hope = true;
				if (int(m->asked.size() + m->cancelled.size()) < m->accepts && (!best || m->soonest() < best->soonest())) best = m;
			}
			if (!best) break;
			s.again = now;
			best->ask(request_for(piece, b));
			if (!asks()) return;  // The module has given up over it, and forgotten its pieces.
		}
		if (b == block && s.from.empty() && !s.settled && !hope) return heard->say({piece, block}, false);
	}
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
	++comparisons;
	auto const partial = handle.get_download_queue();
	auto const& files = files_of(*info);
	for (int const piece : open)
	{
		lt::piece_index_t const index(piece);
		piece_state state;
		std::vector<slot> before;
		bool failed = false;
		if (auto const it = pieces.find(piece); it != pieces.end())
		{
			failed = it->second.failed;
			state.parts = std::move(it->second.parts);
			before = std::move(it->second.blocks);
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
		for (std::size_t i = 0; i < std::min(before.size(), state.blocks.size()); ++i)
			if (before[i].here && state.blocks[i].here)
			{
				state.blocks[i] = std::move(before[i]);
				state.blocks[i].from.clear();
			}
		// Until libtorrent has cleared a failed piece, it has all its blocks and takes none.
		state.failed = failed && !state.done
			&& std::all_of(state.blocks.begin(), state.blocks.end(), [](slot const& b) { return b.here; });
		if (state.failed) for (auto& b : state.blocks) b = slot{};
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
	if (order.empty()) return start_clock();
	// What is not in the order any more is looked up again when it comes back.
	std::set<int> here;
	for (auto const& w : order) here.insert(w.piece);
	for (auto it = pieces.begin(); it != pieces.end();) it = here.count(it->first) ? std::next(it) : pieces.erase(it);
	for (auto it = spoilt.begin(); it != spoilt.end();) it = here.count(it->first) ? std::next(it) : spoilt.erase(it);
	heard->forget([&](int const p) { return !here.count(p); });
	compare(false);
	for (auto* const m : members)  // What nobody wants any more. After an error everything is libtorrent's.
		cancel(*m, [&](member::request const& q) { return asks() && !in_order(q.what); });
	share_out();
	start_clock();
}

// It runs while somebody reads, and until libtorrent has all its peers back. Without a peer there is nothing to do.
void swarm::start_clock()
{
	if (ticking || members.empty() || (!reads && std::none_of(members.begin(), members.end(),
		[](member const* const m) { return m->peer.no_download(); }))) return;
	if (!timer) timer = std::make_unique<boost::asio::steady_timer>(peer_access::context(members.front()->peer));
	if (full) timer->expires_after(check_disk_every);
	else timer->expires_after(check_every);
	timer->async_wait([weak = weak_from_this()](boost::system::error_code const& e)
	{
		if (auto const self = weak.lock(); self && !e) self->guarded([](swarm& s)
		{
			s.ticking = false;
			s.check();
			s.start_clock();
		});
	});
	ticking = true;
}

void swarm::check()
{
	++checks;
	auto const now = steady::now();
	for (auto* const m : members)
	{
		m->cancelled.erase(m->cancelled.begin(), std::find_if(m->cancelled.begin(), m->cancelled.end(),
			[&](member::request const& q) { return between(q.cancelled, now) <= settling; }));
		// Requests that come to nothing. One that has said nothing for so long gets another chance later, like a new one.
		bool const silent = !m->asked.empty() && between(std::max(m->last, m->asked.front().when), now) > 10;
		bool const lost = std::any_of(m->asked.begin(), m->asked.end(), [&](member::request const& q) { return m->lost(q, now); });
		if (!asks() || (!silent && !lost)) continue;
		cancel(*m, [&](member::request const& q) { return silent || m->lost(q, now); });
		m->rest(now);
		if (!silent) continue;
		m->pace = m->spent = 0;
		m->received = m->received_then = 0;
	}
	if (given_up.yes) order.clear();
	lead();
	if (!asks()) return;
	// Also to see when libtorrent has cleared a piece that has failed.
	if (between(compared, now) > compare_every
		|| std::any_of(pieces.begin(), pieces.end(), [](auto const& p) { return p.second.failed; }))
	{
		compared = now;
		compare(true);
	}
	share_out();
}

// Asks this peer for one more block: the first in the order that a reader waits for and nobody was asked for. When there
// is none that it has, the first one it can deliver clearly sooner than the peer that was asked. False when there is
// nothing for it. Counts what is still missing on the way.
bool swarm::give(member& m, moment const now)
{
	if (!asks() || !m.usable(now)) return false;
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
			if (from.size() > 1) from.front()->cancel(request_for(piece, block));
			return asks() && ask(piece, block);  // The module may have given up over the cancel.
		}
	}
	// A reader that goes on has moved the order within milliseconds. Many jump as soon as they have what they wanted.
	if (!missing && between(satisfied, now) < pause) return false;
	// Whoever has a long queue cannot take over a late block, and has much to finish at the next jump.
	if (missing ? double(m.asked.size() + m.cancelled.size()) * m.per_block() > aside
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
	if (!asks()) return;
	auto const now = steady::now();
	consult(now);
	if (!asks()) return;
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

struct waiting
{
	std::vector<range> order;
	int urgent = 0;
};

using states = std::vector<std::pair<int, std::string>>;  // unfinished pieces, with a byte for the state of each block
using question = std::shared_ptr<std::promise<states>>;

struct registry
{
	std::mutex mutex;
	std::map<lt::torrent_handle, std::weak_ptr<swarm>> swarms;
	std::map<lt::torrent_handle, std::weak_ptr<opinions>> opinions_of;
	std::map<lt::torrent_handle, waiting> orders;  // that libtorrent's thread has not taken yet
	std::multimap<lt::torrent_handle, question> questions;  // that it has not answered yet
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
	return given_up.yes && given_up.why.empty() ? "there was no memory left to say why" : given_up.why;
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
		if (given_up.yes) return {};
		try
		{
			auto s = std::make_shared<swarm>(h);
			std::lock_guard<std::mutex> lock(known.mutex);
			for (auto it = known.swarms.begin(); it != known.swarms.end();)
				it = it->second.expired() ? known.swarms.erase(it) : std::next(it);
			for (auto it = known.orders.begin(); it != known.orders.end();)
				it = it->first.is_valid() ? std::next(it) : known.orders.erase(it);
			for (auto it = known.opinions_of.begin(); it != known.opinions_of.end();)
				it = it->second.expired() ? known.opinions_of.erase(it) : std::next(it);
			known.swarms[h] = s;
			known.opinions_of[h] = s->heard;
			return s;
		}
		catch (std::exception const& e) { failed(e.what()); }
		return {};
	});
}

// ranges: (piece, first block, end), in reading order. The first `urgent` of them are waited for.
void read_order(lt::torrent_handle handle, boost::python::list const& ranges, int const urgent)
{
	check_that_it_works();
	waiting next{{}, urgent};
	for (int i = 0; i < boost::python::len(ranges); ++i)
	{
		boost::python::object const r = ranges[i];
		next.order.push_back({boost::python::extract<int>(r[0]), boost::python::extract<int>(r[1]), boost::python::extract<int>(r[2])});
	}
	{
		std::lock_guard<std::mutex> lock(known.mutex);
		known.orders[handle] = std::move(next);
	}
	// All of a plugin belongs to libtorrent's network thread. This is the public way to run something there, and at the
	// end of a session it is as safe as any other call of a handle. No extension is added: the function returns none.
	// It carries nothing with it. libtorrent copies it in that thread, where nobody would catch it if that took memory
	// and there was none.
	try
	{
		handle.add_extension([](lt::torrent_handle const& h, lt::client_data_t) -> std::shared_ptr<lt::torrent_plugin>
		{
			if (auto const s = find_swarm(h)) s->guarded([&](swarm& it)
			{
				waiting taken;
				{
					std::lock_guard<std::mutex> lock(known.mutex);
					auto const found = known.orders.find(h);
					if (found == known.orders.end()) return;  // The call before has taken this one instead of its own.
					taken = std::move(found->second);
					known.orders.erase(found);
				}
				it.take_order(std::move(taken.order), taken.urgent);
			});
			return {};
		});
	}
	catch (lt::system_error const&)  // The torrent is gone.
	{
		std::lock_guard<std::mutex> lock(known.mutex);
		known.orders.erase(handle);
	}
}

// A reader who does not wait for the hash is stopped at a block that came as nothing but zeros. Does another peer say the same?
// False when it says something else, when nobody can be asked or answers in time, and when the piece has passed its hash
// meanwhile: it may have been fetched again since the block was read. Waits so many seconds to find out, and gives None when that
// is not enough. Without a second to wait nobody is asked.
boost::python::object agreed(lt::torrent_handle handle, int const piece, int const block, double const seconds)
try
{
	std::shared_ptr<opinions> heard;
	{
		std::lock_guard<std::mutex> lock(known.mutex);
		if (auto const it = known.opinions_of.find(handle); it != known.opinions_of.end()) heard = it->second.lock();
	}
	if (!heard || given_up.yes) return boost::python::object(false);
	opinions::place const where{piece, block};
	enum { unknown, no, yes } answer = unknown;
	auto const look = [&]
	{
		auto const it = heard->said.find(where);
		answer = it != heard->said.end() ? (it->second ? yes : no) : heard->passed.count(piece) ? no : unknown;
		return answer != unknown;
	};
	auto const in = [](moment const from, double const time)
		{ return from + std::chrono::duration_cast<steady::duration>(std::chrono::duration<double>(time)); };
	bool first = false;
	moment last{};
	{
		std::lock_guard<std::mutex> lock(heard->mutex);
		if (!look() && seconds > 0)
		{
			auto const now = steady::now();
			auto const [it, made] = heard->stops.emplace(where, now);
			first = made || now >= in(it->second, enough);
			if (first) it->second = now;  // Or it was left there by a reader who has gone away.
			last = in(it->second, enough);
		}
	}
	// In libtorrent's thread, like read_order(). It carries nothing with it either.
	if (first) handle.add_extension([](lt::torrent_handle const& h, lt::client_data_t) -> std::shared_ptr<lt::torrent_plugin>
	{
		if (auto const s = find_swarm(h)) s->guarded([](swarm& it) { it.consult(steady::now()); });
		return {};
	});
	if (last != moment{})
	{
		Py_BEGIN_ALLOW_THREADS
		{
			std::unique_lock<std::mutex> lock(heard->mutex);
			heard->news.wait_until(lock, std::min(in(steady::now(), seconds), last), look);
		}
		Py_END_ALLOW_THREADS
		if (answer == unknown && steady::now() >= last)
		{
			heard->say(where, false);
			answer = no;
		}
	}
	return answer == unknown ? boost::python::object() : boost::python::object(answer == yes);
}
catch (std::exception const&) { return boost::python::object(false); }  // The torrent is gone, or there is no memory left.

// The unfinished pieces of a torrent, with the state of their blocks: [(piece, bytes)]. libtorrent keeps the blocks of all
// torrents in a single buffer, and its own binding reads that after the call. By then compare() may have filled it anew,
// and moved it. So with this plugin they are copied in libtorrent's thread, where nothing comes between.
boost::python::list partial_pieces(lt::torrent_handle handle)
{
	auto const mine = std::make_shared<std::promise<states>>();
	auto future = mine->get_future();
	auto const forget = [&]
	{
		std::lock_guard<std::mutex> lock(known.mutex);
		for (auto it = known.questions.begin(); it != known.questions.end();)
			it = it->second == mine ? known.questions.erase(it) : std::next(it);
	};
	{
		std::lock_guard<std::mutex> lock(known.mutex);
		known.questions.emplace(handle, mine);
	}
	try
	{
		// It carries nothing with it, see read_order().
		handle.add_extension([](lt::torrent_handle const& h, lt::client_data_t) -> std::shared_ptr<lt::torrent_plugin>
		{
			for (;;)
			{
				question next;
				{
					std::lock_guard<std::mutex> lock(known.mutex);
					auto const found = known.questions.find(h);
					if (found == known.questions.end()) return {};
					next = std::move(found->second);
					known.questions.erase(found);
				}
				try
				{
					states all;
					for (auto const& p : h.get_download_queue())
					{
						std::string blocks(std::size_t(p.blocks_in_piece), '\0');
						for (int i = 0; i < p.blocks_in_piece; ++i) blocks[std::size_t(i)] = char(p.blocks[i].state);
						all.emplace_back(static_cast<int>(p.piece_index), std::move(blocks));
					}
					next->set_value(std::move(all));
				}
				catch (...) { next->set_exception(std::current_exception()); }
			}
		});
	}
	catch (...)  // The torrent is gone.
	{
		forget();
		throw;
	}
	auto status = std::future_status::timeout;
	Py_BEGIN_ALLOW_THREADS
	status = future.wait_for(std::chrono::seconds(5));
	Py_END_ALLOW_THREADS
	if (status != std::future_status::ready)
	{
		forget();
		throw std::runtime_error("libtorrent's thread does not answer");
	}
	boost::python::list result;
	for (auto const& [piece, blocks] : future.get())
		result.append(boost::python::make_tuple(piece, boost::python::object(boost::python::handle<>(
			PyBytes_FromStringAndSize(blocks.data(), Py_ssize_t(blocks.size()))))));
	return result;
}

// What the plugin holds of a torrent, for tests and for whoever looks for a leak. Waits for libtorrent's thread.
boost::python::dict look(lt::torrent_handle handle)
{
	auto const answer = std::make_shared<std::promise<std::map<std::string, long>>>();
	auto future = answer->get_future();
	handle.add_extension([answer](lt::torrent_handle const& h, lt::client_data_t) -> std::shared_ptr<lt::torrent_plugin>
	{
		try
		{
			std::map<std::string, long> held;
			if (auto const s = find_swarm(h))
			{
				held = {{"order", s->order.size()}, {"pieces", s->pieces.size()}, {"spoilt", s->spoilt.size()},
					{"ticking", s->ticking}, {"checks", s->checks}, {"compared", s->comparisons}};
				for (auto const* const m : s->members)
				{
					held["cancelled"] += long(m->cancelled.size());
					held["ours"] += long(std::count_if(m->asked.begin(), m->asked.end(), [](auto const& q) { return q.ours; }));
					held["peers"] += m->peer.no_download();
				}
			}
			answer->set_value(held);
		}
		catch (std::exception const&) { answer->set_value({}); }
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

#ifdef CHECK_FLAGS
// For a library that no package of Debian vouches for: was it built with the flags that its .pc file names? If not, its members are elsewhere.
// Those that this file reaches into have to hold what libtorrent itself says of them: what it may still dial at once, and the
// points of a peer that sent all of so many good pieces.
bool fits(lt::torrent_handle handle, int const dials, int const pieces)
{
	auto const answer = std::make_shared<std::promise<bool>>();
	auto future = answer->get_future();
	handle.add_extension([=](lt::torrent_handle const& h, lt::client_data_t) -> std::shared_ptr<lt::torrent_plugin>
	{
		auto const s = find_swarm(h);
		auto const t = h.native_handle();
		answer->set_value(s && t && s->members.size() == 1 && allowance(*t) == dials
			&& std::all_of(s->members.begin(), s->members.end(), [&](member const* const m)
			{
				lt::peer_info said;
				m->peer.get_peer_info(said);
				auto const* const p = m->peer.peer_info_struct();
				return p && p->connection == &m->peer && p->trust_points == pieces && peer_access::quota(m->peer) == said.send_quota
					&& peer_access::queue(m->peer) == said.target_dl_queue_length;
			}));
		return {};
	});
	return future.wait_for(std::chrono::seconds(5)) == std::future_status::ready && future.get();
}
#endif

} // namespace

BOOST_PYTHON_MODULE(_swarm)
{
	boost::python::def("attach", attach);
	boost::python::def("read_order", read_order);
	boost::python::def("agreed", agreed);
	boost::python::def("failure", failure);
	boost::python::def("give_up", give_up);
	boost::python::def("start_over", start_over);
	boost::python::def("partial_pieces", partial_pieces);
	boost::python::def("look", look);
	boost::python::def("library", library);
#ifdef CHECK_FLAGS
	boost::python::def("fits", fits);
#endif
#ifdef MEMORY_RUNS_OUT
	boost::python::def("fail_after", +[](long const n, long const more) { more_that_fail = more; allocations_left = n; });
	boost::python::def("left", +[] { return allocations_left.load(); });
	boost::python::def("fail_next", +[](std::string const& what, int const more) { (what == "request" ? request_fails : cancel_fails) = more; });
#endif
}
