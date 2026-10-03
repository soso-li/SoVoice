import UIKit

@MainActor
final class MediaCardCell: UICollectionViewCell {
    private let heading = UILabel()
    private let cover = UIImageView()
    private let duration = PaddedLabel()
    private let metadata = UILabel()
    private let stateLabel = UILabel()
    private let stack = UIStackView()
    private let copy = UIStackView()
    private var coverConstraints: [NSLayoutConstraint] = []
    private var compact = false
    private var hovering = false
    private var thumbnailTask: Task<Void, Never>?
    private var thumbnailURL: String?

    override init(frame: CGRect) {
        super.init(frame: frame)
        heading.font = UIFontMetrics(forTextStyle: .subheadline).scaledFont(for: Typography.font(size: 14, bold: true))
        heading.numberOfLines = 3
        heading.adjustsFontForContentSizeCategory = true
        metadata.font = Typography.ui(.caption1)
        metadata.numberOfLines = 1
        metadata.adjustsFontForContentSizeCategory = true
        metadata.textColor = WebPalette.secondary
        stateLabel.font = Typography.ui(.caption1)
        stateLabel.adjustsFontForContentSizeCategory = true
        stateLabel.numberOfLines = 1
        cover.backgroundColor = .tertiarySystemFill
        cover.tintColor = .tertiaryLabel
        cover.clipsToBounds = true
        cover.layer.cornerRadius = 8
        cover.accessibilityElementsHidden = true
        // The duration sits on the cover, as on the web, so the metadata line is not read as a time of day.
        duration.font = UIFontMetrics(forTextStyle: .caption2).scaledFont(for: .monospacedDigitSystemFont(ofSize: 11, weight: .semibold))
        duration.adjustsFontForContentSizeCategory = true
        duration.textColor = .white
        duration.backgroundColor = UIColor(white: 0.06, alpha: 0.74)
        duration.layer.cornerRadius = 4
        duration.clipsToBounds = true
        cover.addSubview(duration)
        duration.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            duration.trailingAnchor.constraint(equalTo: cover.trailingAnchor, constant: -4),
            duration.bottomAnchor.constraint(equalTo: cover.bottomAnchor, constant: -4),
        ])
        [heading, metadata, stateLabel].forEach { copy.addArrangedSubview($0) }
        copy.axis = .vertical
        copy.spacing = 5
        copy.isLayoutMarginsRelativeArrangement = true
        copy.directionalLayoutMargins = .init(top: 12, leading: 12, bottom: 12, trailing: 12)
        stack.addArrangedSubview(cover)
        stack.addArrangedSubview(copy)
        stack.axis = .vertical
        stack.spacing = 0
        stack.alignment = .fill
        contentView.backgroundColor = WebPalette.surface
        contentView.layer.cornerRadius = 8
        contentView.clipsToBounds = true
        contentView.addSubview(stack)
        stack.translatesAutoresizingMaskIntoConstraints = false
        cover.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: contentView.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: contentView.trailingAnchor),
            stack.topAnchor.constraint(equalTo: contentView.topAnchor),
            stack.bottomAnchor.constraint(equalTo: contentView.bottomAnchor),
        ])
        isAccessibilityElement = true
        accessibilityTraits = .button
        // A pointer (Mac, iPad trackpad) outlines the card a click would open.
        addGestureRecognizer(UIHoverGestureRecognizer(target: self, action: #selector(hover(_:))))
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override func prepareForReuse() {
        super.prepareForReuse()
        thumbnailTask?.cancel()
        thumbnailURL = nil
        cover.image = nil
        hovering = false
    }

    override func preferredLayoutAttributesFitting(_ layoutAttributes: UICollectionViewLayoutAttributes) -> UICollectionViewLayoutAttributes {
        let size = contentView.systemLayoutSizeFitting(
            CGSize(width: layoutAttributes.size.width, height: 0),
            withHorizontalFittingPriority: .required,
            verticalFittingPriority: .fittingSizeLevel
        )
        layoutAttributes.size.height = ceil(size.height)
        return layoutAttributes
    }

    func configure(_ item: MediaListItem, compact: Bool) {
        self.compact = compact
        NSLayoutConstraint.deactivate(coverConstraints)
        stack.axis = compact ? .horizontal : .vertical
        stack.alignment = compact ? .top : .fill
        stack.spacing = compact ? 10 : 0
        stack.isLayoutMarginsRelativeArrangement = compact
        stack.directionalLayoutMargins = .init(top: 9, leading: 9, bottom: 9, trailing: 9)
        copy.directionalLayoutMargins = compact ? .zero : .init(top: 12, leading: 12, bottom: 12, trailing: 12)
        coverConstraints = compact
            ? [cover.widthAnchor.constraint(equalToConstant: 96), cover.heightAnchor.constraint(equalToConstant: 58)]
            : [cover.heightAnchor.constraint(equalTo: cover.widthAnchor, multiplier: 9.0 / 16.0)]
        NSLayoutConstraint.activate(coverConstraints)
        updateSelection()
        heading.text = item.title
        metadata.text = [item.creator, relativeDateLabel(item.createdAt)].compactMap { $0 }.joined(separator: " · ")
        duration.text = item.durationLabel
        duration.isHidden = item.durationLabel == nil
        // Readable is the normal state and completion has its own switch, so the line
        // only names processing states that still need a look; attention stands out.
        let state = item.state.label
        let attention = item.state == .needsAttention
        let color = attention ? WebPalette.attention : WebPalette.secondary
        stateLabel.isHidden = item.state == .readable
        if attention, let icon = UIImage(systemName: "exclamationmark.circle.fill",
                                          withConfiguration: UIImage.SymbolConfiguration(font: stateLabel.font)) {
            let text = NSMutableAttributedString(attachment: NSTextAttachment(image: icon.withTintColor(color, renderingMode: .alwaysOriginal)))
            text.append(NSAttributedString(string: " " + state))
            text.addAttributes([.foregroundColor: color, .font: stateLabel.font as Any], range: NSRange(location: 0, length: text.length))
            stateLabel.attributedText = text
        } else {
            stateLabel.text = state
            stateLabel.textColor = color
        }
        accessibilityLabel = item.title
        accessibilityValue = [item.source.label, metadata.text, item.durationLabel, state, item.isCompleted ? "已完成" : nil]
            .compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
        accessibilityIdentifier = "media-card-\(item.mediaID)"
        guard thumbnailURL != item.coverURL || cover.image == nil else { return }
        thumbnailTask?.cancel()
        thumbnailURL = item.coverURL
        cover.image = UIImage(systemName: "photo")
        cover.contentMode = .scaleAspectFit
        guard let value = item.coverURL, let url = URL(string: value),
              url.scheme?.lowercased() == "https", url.user == nil, url.password == nil else { return }
        thumbnailTask = Task { [weak self] in
            // Covers never use Hub credentials, cookies or persistent caches.
            let transport = URLSessionTransport(configuration: .ephemeral)
            var request = URLRequest(url: url, timeoutInterval: 15)
            request.setValue("image/*", forHTTPHeaderField: "Accept")
            guard let response = try? await transport.send(request), !Task.isCancelled,
                  response.statusCode == 200, let image = UIImage(data: response.data),
                  let self, thumbnailURL == value else { return }
            cover.image = image
            cover.contentMode = .scaleAspectFill
        }
    }

    override var isSelected: Bool { didSet { updateSelection() } }

    @objc private func hover(_ recognizer: UIHoverGestureRecognizer) {
        hovering = recognizer.state == .began || recognizer.state == .changed
        updateSelection()
    }

    private func updateSelection() {
        contentView.backgroundColor = compact ? (isSelected || hovering ? WebPalette.surface : .clear) : WebPalette.surface
        contentView.layer.borderWidth = isSelected ? 2 : (compact && !hovering ? 0 : 1)
        let border = isSelected ? WebPalette.accentText : (hovering ? WebPalette.secondary : WebPalette.line)
        contentView.layer.borderColor = border.resolvedColor(with: traitCollection).cgColor
    }
}

private final class PaddedLabel: UILabel {
    private let insets = UIEdgeInsets(top: 1, left: 5, bottom: 1, right: 5)
    override func drawText(in rect: CGRect) { super.drawText(in: rect.inset(by: insets)) }
    override var intrinsicContentSize: CGSize {
        let size = super.intrinsicContentSize
        return CGSize(width: size.width + insets.left + insets.right, height: size.height + insets.top + insets.bottom)
    }
}

enum WebPalette {
    static let background = color(0xf3f3f1, 0x1e1f24)
    static let surface = color(0xfdfdfc, 0x26272d)
    static let secondary = color(0x6b6d75, 0x92949e)
    static let line = color(0xdeded8, 0x383a44)
    static let accent = color(0xe5a00d, 0xe5a00d)
    // Amber text and icons need a darker light-mode shade to reach 4.5:1; fills keep `accent`.
    static let accentText = color(0x936608, 0xe5a00d)
    static let attention = color(0xb42318, 0xff8a80)
    static let attentionBackground = color(0xfbe9e7, 0x3a201d)

    private static func color(_ light: UInt32, _ dark: UInt32) -> UIColor {
        UIColor { traits in
            let hex = traits.userInterfaceStyle == .dark ? dark : light
            return UIColor(red: CGFloat((hex >> 16) & 255) / 255,
                           green: CGFloat((hex >> 8) & 255) / 255,
                           blue: CGFloat(hex & 255) / 255, alpha: 1)
        }
    }
}
