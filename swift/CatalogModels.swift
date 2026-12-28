import Foundation

// MARK: - Manifest (Incremental CDN Sync)

public struct CatalogManifest: Codable, Sendable {
    public let schemaVersion: Int
    public let generatedAt: String
    public let bookCount: Int
    public let seriesCount: Int
    public let files: [String: ManifestFileInfo]
}

public struct ManifestFileInfo: Codable, Sendable {
    public let bytes: Int
    public let sha256: String
}

// MARK: - Home Poster Wall (home.json)

public struct HomePosterWall: Codable, Sendable {
    public let schemaVersion: Int
    public let generatedAt: String
    public let cdnBaseUrl: String
    public let hero: [HeroBannerItem]
    public let sections: [PosterSection]
    public let series: [BookSeriesCollection]
}

public struct HeroBannerItem: Codable, Identifiable, Sendable {
    public var id: String { bookId }
    public let bookId: String
    public let badge: String
    public let title: String
    public let tagline: String
    public let summary: String
    public let author: String
    public let categories: [String]
    public let status: BookStatus
    public let year: Int?
    public let wordCount: Int
    public let rating: Double?
    public let coverUrl: String
    public let dominantColor: String
    public let accentColor: String
}

public enum SectionLayout: String, Codable, Sendable {
    case posterRow = "poster_row"
    case rankedRow = "ranked_row"
    case collectionRow = "collection_row"
    case compactGrid = "compact_grid"
}

public struct PosterCardItem: Codable, Identifiable, Sendable {
    public let id: String
    public let title: String
    public let author: String
    public let categories: [String]
    public let status: BookStatus
    public let rating: Double?
    public let licenseType: LicenseType
    public let coverUrl: String
    public let dominantColor: String
    public let accentColor: String
}

public struct BookSeriesCollection: Codable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let description: String
    public let author: String
    public let bookIds: [String]
}

public enum SectionPayload: Sendable {
    case books([PosterCardItem])
    case collections([BookSeriesCollection])
}

public struct PosterSection: Codable, Identifiable, Sendable {
    public let id: String
    public let title: String
    public let subtitle: String
    public let layout: SectionLayout
    public let payload: SectionPayload

    private enum CodingKeys: String, CodingKey {
        case id, title, subtitle, layout, items
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        title = try c.decode(String.self, forKey: .title)
        subtitle = try c.decodeIfPresent(String.self, forKey: .subtitle) ?? ""
        layout = try c.decode(SectionLayout.self, forKey: .layout)
        switch layout {
        case .collectionRow:
            payload = .collections(try c.decode([BookSeriesCollection].self, forKey: .items))
        default:
            payload = .books(try c.decode([PosterCardItem].self, forKey: .items))
        }
    }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(id, forKey: .id)
        try c.encode(title, forKey: .title)
        try c.encode(subtitle, forKey: .subtitle)
        try c.encode(layout, forKey: .layout)
        switch payload {
        case .books(let items): try c.encode(items, forKey: .items)
        case .collections(let cols): try c.encode(cols, forKey: .items)
        }
    }
}

// MARK: - Dual-Metric (Heat + Rating) x Daily / Weekly / Monthly Charts (charts.json)

public enum ChartMetric: String, CaseIterable, Codable, Identifiable, Hashable, Sendable {
    case heat
    case rating

    public var id: String { rawValue }

    public var label: String {
        switch self {
        case .heat: return "热度榜"
        case .rating: return "口碑评分榜"
        }
    }

    public var shortLabel: String {
        switch self {
        case .heat: return "热度榜"
        case .rating: return "口碑榜"
        }
    }

    public var systemImage: String {
        switch self {
        case .heat: return "flame.fill"
        case .rating: return "star.fill"
        }
    }
}

public enum ChartPeriod: String, CaseIterable, Codable, Identifiable, Hashable, Sendable {
    case daily
    case weekly
    case monthly

    public var id: String { rawValue }

    public var shortLabel: String {
        switch self {
        case .daily: return "日榜"
        case .weekly: return "周榜"
        case .monthly: return "月榜"
        }
    }

    public var fullLabel: String {
        switch self {
        case .daily: return "日度飙升"
        case .weekly: return "周度热推"
        case .monthly: return "月度殿堂"
        }
    }
}

public struct RankedBookItem: Codable, Identifiable, Hashable, Sendable {
    public let rank: Int
    public let rankDelta: Int
    public let heatScore: Int
    public let heatLabel: String
    public let sourceTag: String
    public let id: String
    public let title: String
    public let author: String
    public let categories: [String]
    public let status: BookStatus
    public let wordCount: Int
    public let rating: Double?
    public let licenseType: LicenseType
    public let tagline: String
    public let coverUrl: String
    public let dominantColor: String
    public let accentColor: String
}

/// Compact per-category rank reference resolved in O(1) via CatalogRepository.
public struct RankedEntryRef: Codable, Hashable, Sendable {
    public let rank: Int
    public let rankDelta: Int
    public let heatScore: Int
    public let heatLabel: String
    public let sourceTag: String
    public let bookId: String
}

public struct ChartBoard: Codable, Identifiable, Sendable {
    public var id: String { "\(metric.rawValue)_\(period.rawValue)" }
    public let metric: ChartMetric
    public let period: ChartPeriod
    public let title: String
    public let subtitle: String
    public let updatedAt: String
    public let items: [RankedBookItem]
    public let categoryRankings: [String: [RankedEntryRef]]

    private enum CodingKeys: String, CodingKey {
        case metric, period, title, subtitle, updatedAt, items, categoryRankings
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        metric = try c.decodeIfPresent(ChartMetric.self, forKey: .metric) ?? .heat
        period = try c.decode(ChartPeriod.self, forKey: .period)
        title = try c.decode(String.self, forKey: .title)
        subtitle = try c.decodeIfPresent(String.self, forKey: .subtitle) ?? ""
        updatedAt = try c.decodeIfPresent(String.self, forKey: .updatedAt) ?? ""
        items = try c.decodeIfPresent([RankedBookItem].self, forKey: .items) ?? []
        categoryRankings = try c.decodeIfPresent([String: [RankedEntryRef]].self, forKey: .categoryRankings) ?? [:]
    }
}

public struct ChartsBundle: Codable, Sendable {
    public let schemaVersion: Int
    public let generatedAt: String
    public let boards: [ChartBoard]
}

// MARK: - Categories Explorer (categories.json)

public struct CategoryGroup: Codable, Identifiable, Hashable, Sendable {
    public let id: String
    public let name: String
    public let subtitle: String
    public let systemImage: String
    public let accentColor: String
    public let bookCount: Int
    public let bookIds: [String]
}

public struct CategoriesBundle: Codable, Sendable {
    public let schemaVersion: Int
    public let generatedAt: String
    public let categories: [CategoryGroup]
}

// MARK: - Offline Catalog Index (catalog.json / catalog.json.gz)

public enum BookStatus: String, Codable, Sendable {
    case completed, ongoing, hiatus
}

public enum LicenseType: String, Codable, Sendable {
    case metadataOnly = "metadata_only"
    case publicDomain = "public_domain"
}

public struct CatalogIndex: Codable, Sendable {
    public let schemaVersion: Int
    public let generatedAt: String
    public let books: [CatalogEntry]
}

public struct CatalogEntry: Codable, Identifiable, Sendable {
    public let id: String
    public let title: String
    public let author: String
    public let searchKeys: [String]
    public let categories: [String]
    public let status: BookStatus
    public let wordCount: Int
    public let year: Int?
    public let rating: Double?
    public let licenseType: LicenseType
    public let tagline: String
    public let coverUrl: String
    public let dominantColor: String
    public let accentColor: String
    public let summary: String

    public init(
        id: String,
        title: String,
        author: String,
        searchKeys: [String] = [],
        categories: [String] = [],
        status: BookStatus = .completed,
        wordCount: Int = 0,
        year: Int? = nil,
        rating: Double? = nil,
        licenseType: LicenseType = .metadataOnly,
        tagline: String = "",
        coverUrl: String = "",
        dominantColor: String = "#1C2738",
        accentColor: String = "#D4AF6A",
        summary: String = ""
    ) {
        self.id = id
        self.title = title
        self.author = author
        self.searchKeys = searchKeys
        self.categories = categories
        self.status = status
        self.wordCount = wordCount
        self.year = year
        self.rating = rating
        self.licenseType = licenseType
        self.tagline = tagline
        self.coverUrl = coverUrl
        self.dominantColor = dominantColor
        self.accentColor = accentColor
        self.summary = summary
    }

    private enum CodingKeys: String, CodingKey {
        case id, title, author, searchKeys, categories, status, wordCount, year, rating, licenseType, tagline, coverUrl, dominantColor, accentColor, summary
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        title = try c.decode(String.self, forKey: .title)
        author = try c.decode(String.self, forKey: .author)
        searchKeys = try c.decodeIfPresent([String].self, forKey: .searchKeys) ?? []
        categories = try c.decodeIfPresent([String].self, forKey: .categories) ?? []
        status = try c.decode(BookStatus.self, forKey: .status)
        wordCount = try c.decodeIfPresent(Int.self, forKey: .wordCount) ?? 0
        year = try c.decodeIfPresent(Int.self, forKey: .year)
        rating = try c.decodeIfPresent(Double.self, forKey: .rating)
        licenseType = try c.decode(LicenseType.self, forKey: .licenseType)
        tagline = try c.decodeIfPresent(String.self, forKey: .tagline) ?? ""
        coverUrl = try c.decodeIfPresent(String.self, forKey: .coverUrl) ?? ""
        dominantColor = try c.decodeIfPresent(String.self, forKey: .dominantColor) ?? "#1C2738"
        accentColor = try c.decodeIfPresent(String.self, forKey: .accentColor) ?? "#D4AF6A"
        summary = try c.decodeIfPresent(String.self, forKey: .summary) ?? ""
    }
}

// MARK: - Detail Payload (books/{id}.json)

public struct BookDetailMetadata: Codable, Identifiable, Sendable {
    public let id: String
    public let title: String
    public let aliases: [String]
    public let author: String
    public let language: String
    public let licenseType: LicenseType
    public let status: BookStatus
    public let wordCount: Int
    public let year: Int?
    public let categories: [String]
    public let tags: [String]
    public let rating: Double?
    public let popularity: Int
    public let tagline: String
    public let summary: String
    public let seriesId: String?
    public let seriesOrder: Int?
    public let publicDomainUrl: String?
    public let coverUrl: String
    public let dominantColor: String
    public let accentColor: String
    public let isDarkCover: Bool
    public let series: BookSeriesCollection?
    public let related: [PosterCardItem]
}

// MARK: - Local Filename Cleaner & Scraper Matcher (WebDAV / Local TXT / EPUB)

public enum BookTitleNormalizer {
    public static func normalize(_ raw: String) -> String {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let patterns = [
            "\\.(txt|epub|azw3|mobi|pdf|cbz)$",
            "[\\[\\(（【].*?[\\]\\)）】]",
            "[《》]",
            "(精校版?|全本|完结|未删减|无错|校对版?|典藏版?|珍藏版?|完整版?|番外|合集)",
            "[\\s\\-_·•:：,，.。!！?？~～'\"`]+"
        ]
        for pattern in patterns {
            s = s.replacingOccurrences(of: pattern, with: "", options: .regularExpression)
        }
        return s
    }

    /// Matches a messy filename like "[精校全本]诡秘之主-爱潜水的乌贼.txt" against the local catalog index.
    public static func match(filename: String, in catalog: [CatalogEntry]) -> CatalogEntry? {
        let cleaned = normalize(filename)
        guard !cleaned.isEmpty else { return nil }
        // 1. Exact key match first
        if let exact = catalog.first(where: { $0.searchKeys.contains(cleaned) }) {
            return exact
        }
        // 2. Contains match (prefer longest searchKey to avoid false positives on short aliases)
        return catalog
            .compactMap { entry -> (CatalogEntry, Int)? in
                let bestLen = entry.searchKeys
                    .filter { $0.count >= 2 && (cleaned.contains($0) || $0.contains(cleaned)) }
                    .map(\.count)
                    .max()
                return bestLen.map { (entry, $0) }
            }
            .max(by: { $0.1 < $1.1 })?
            .0
    }
}
